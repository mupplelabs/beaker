from __future__ import annotations

from typing import Any

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
    status,
)
from fastapi.responses import FileResponse, JSONResponse
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import get_session
from app.models import (
    Category,
    Item,
    ItemPreviewMode,
    ItemStock,
    LocationHierarchyType,
    LocationType,
    RestockStatus,
    StorageLocation,
    SystemSetting,
)
from app.schemas import (
    AdminRoleCreateRequest,
    AdminRoleUpdateRequest,
    AdminUserCreateRequest,
    AdminUserUpdateRequest,
    AppearanceSettingsUpdateRequest,
    AuthKioskPinRequest,
    AuthKioskRfidRequest,
    AuthLoginRequest,
    AuthSetupRequest,
    CabinetBBoxBatchRequest,
    CategoryMergeRequest,
    CategoryMoveRequest,
    CategoryRenameRequest,
    CollectionAnnotationRequest,
    CsvMappingConfirmRequest,
    CustomThemeSaveRequest,
    DomainInventoryStatSchema,
    GenericSettingsUpdateRequest,
    ItemCreateRequest,
    ItemUpdateRequest,
    KiCadSettingsUpdateRequest,
    KioskSettingsUpdateRequest,
    LLMConnectionTestRequest,
    LLMModelsQueryRequest,
    LLMSettingsUpdateRequest,
    LocationCreate,
    LocationGridGenerateRequest,
    LocationUpdate,
    OIDCSettingsUpdateRequest,
    PartLensConnectionTestRequest,
    PartLensRetryRequest,
    PartLensSettingsUpdateRequest,
    PluginToggleRequest,
    RestockReceiveRequest,
    RestockUpdateRequest,
    StockAdjustRequest,
    SystemSettingItemSchema,
    TextCaptureRequest,
    VisualBBoxPayload,
    WorkshopStatisticsResponse,
)
from app.services import (
    ALL_PERMISSIONS,
    AiJobService,
    AuthError,
    AuthService,
    BackupService,
    CurrentUserContext,
    ImageService,
    ImmutableSettingError,
    InvalidCredentialsError,
    InventoryService,
    LLMService,
    LocationHasStockError,
    PINRateLimitError,
    PartLensSyncService,
    QrService,
    RFIDDisabledError,
    RFIDRateLimitError,
    RestockService,
    SetupAlreadyCompletedError,
    SettingsService,
    ToolExecutionError,
    ToolNotFoundError,
    ToolPermissionError,
    enforce_plugin_write_access,
    get_current_user,
    get_footprint_service,
    get_i18n_service,
    get_plugin_loader_service,
    get_theme_loader_service,
    get_tool_loader_service,
    require_any_permission,
    require_permission,
)
from app.services.i18n_service import LOCALE_COOKIE_NAME
from app.services.theme_service import BrandingAssetTooLargeError, MAX_BRANDING_ASSET_BYTES

router = APIRouter(prefix="/api", tags=["api"])


@router.get("/health")
async def health_check(
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> dict[str, object]:
    settings = get_settings()
    journal_mode = "unknown"
    if settings.database_url and settings.database_url.startswith("sqlite"):
        row = (await session.execute(text("PRAGMA journal_mode;"))).first()
        if row:
            journal_mode = str(row[0])
    fp_service = get_footprint_service()
    eff_partlens = await SettingsService.get_effective_partlens_config(session)
    return {
        "status": "ok",
        "app": settings.app_name,
        "version": settings.app_version,
        "auth_mode": settings.auth_mode,
        "partlens_enabled": eff_partlens.enabled,
        "journal_mode": journal_mode,
        "user": current_user.username,
        "footprints_indexed": fp_service.total_count,
    }


async def _enforce_existing_item_write_access(
    session: AsyncSession,
    current_user: CurrentUserContext,
    item_id: int,
) -> Item:
    item = await session.get(Item, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail=f"Item #{item_id} not found.")
    await enforce_plugin_write_access(session, current_user, item.plugin_type)
    return item


@router.post("/locale/{locale}")
async def switch_locale(
    locale: str,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> JSONResponse:
    i18n = get_i18n_service()
    normalized = i18n.normalize_locale(locale)
    if not normalized:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Unsupported locale")
    await AuthService.persist_user_locale(session, current_user, normalized)
    resp = JSONResponse({"status": "ok", "locale": normalized, "user": current_user.username})
    resp.set_cookie(
        key=LOCALE_COOKIE_NAME,
        value=normalized,
        max_age=60 * 60 * 24 * 365,
        path="/",
        httponly=False,
        samesite="lax",
    )
    return resp


@router.get("/qr/resolve")
async def resolve_qr_code(
    code: str = Query(..., min_length=1),
    session: AsyncSession = Depends(get_session),
    _current_user: CurrentUserContext = Depends(get_current_user),
) -> dict[str, object]:
    parsed = QrService.parse_code(code)
    if parsed.kind == "location" and parsed.entity_id is not None:
        loc = await InventoryService.get_location(session, parsed.entity_id)
        if loc is None:
            raise HTTPException(status_code=404, detail=f"Location BKR:LOC:{parsed.entity_id} not found")
        return {
            "kind": "location",
            "id": loc.id,
            "code": loc.code,
            "name": loc.name,
            "redirect_url": f"/locations/{loc.id}",
        }
    if parsed.kind == "item" and parsed.entity_id is not None:
        summary = await InventoryService.get_item_summary(session, parsed.entity_id)
        if summary is None:
            raise HTTPException(status_code=404, detail=f"Item BKR:ITEM:{parsed.entity_id} not found")
        return {
            "kind": "item",
            "id": summary.item.id,
            "code": summary.item.code,
            "name": summary.item.name,
            "redirect_url": f"/items/{summary.item.id}",
        }
    raise HTTPException(status_code=400, detail="Unrecognized QR code format. Expected BKR:LOC:<id> or BKR:ITEM:<id>.")


@router.get("/qr/svg")
async def render_qr_svg(
    payload: str = Query(..., min_length=1, max_length=256),
    _current_user: CurrentUserContext = Depends(get_current_user),
) -> Response:
    svg = QrService.generate_svg(payload)
    return Response(content=svg, media_type="image/svg+xml")


@router.get("/footprints/search")
async def search_footprints(
    q: str = Query(default="", max_length=120),
    group: str = Query(default="all", max_length=40),
    limit: int = Query(default=60, ge=1, le=250),
    _current_user: CurrentUserContext = Depends(get_current_user),
) -> dict[str, object]:
    fp_service = get_footprint_service()
    results = fp_service.search(query=q, group=group, limit=limit)
    return {
        "count": len(results),
        "total_indexed": fp_service.total_count,
        "matched_images": fp_service.image_count,
        "footprints": results,
    }


@router.get("/footprints/resolve")
async def resolve_footprint(
    identifier: str = Query(default="", alias="id"),
    _current_user: CurrentUserContext = Depends(get_current_user),
) -> dict[str, object]:
    found = get_footprint_service().resolve_one(identifier)
    return {"found": bool(found), "footprint": found}


@router.get("/footprints/image")
async def get_footprint_image(
    path: str = Query(..., min_length=1),
    _current_user: CurrentUserContext = Depends(get_current_user),
) -> FileResponse:
    resolved = get_footprint_service().resolve_image_file(path)
    if resolved is None:
        raise HTTPException(status_code=404, detail="Footprint image not found")
    return FileResponse(resolved)


@router.post("/ai/capture-text")
async def capture_text_api(
    body: TextCaptureRequest,
    session: AsyncSession = Depends(get_session),
    _current_user: CurrentUserContext = Depends(require_permission("item:create")),
) -> dict[str, object]:
    outcome = await LLMService.capture_from_text(
        session=session,
        prompt_text=body.prompt_text,
        target_language=body.target_language,
    )
    return {
        "result": outcome.result.model_dump(),
        "items": [item.model_dump() for item in outcome.items],
        "detections": [det.model_dump() for det in outcome.detections],
        "latency_ms": outcome.latency_ms,
        "provider_used": outcome.provider_used,
        "used_fallback": outcome.used_fallback,
        "warning": outcome.warning,
    }


@router.post("/ai/capture-multimodal")
async def capture_multimodal_api(
    image: UploadFile | None = File(default=None),
    webcam_image_base64: str = Form(default=""),
    prompt_text: str = Form(default=""),
    plugin_type: str = Form(default="electronics"),
    target_language: str = Form(default="en"),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("item:create")),
) -> dict[str, object]:
    await enforce_plugin_write_access(session, current_user, plugin_type)
    raw_bytes: bytes | None = None
    if image is not None and image.filename:
        data = await image.read()
        if data:
            raw_bytes = data
    elif webcam_image_base64.strip():
        try:
            raw_bytes = ImageService.decode_data_url(webcam_image_base64)
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid base64 image payload: {exc}",
            ) from exc

    if not raw_bytes and not prompt_text.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Provide an image, a text description, or both.",
        )

    staged_url: str | None = None
    image_meta: dict[str, object] | None = None
    llm_image_bytes: bytes | None = None

    if raw_bytes:
        try:
            processed = ImageService.normalize_and_compress(raw_bytes)
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Unsupported or corrupted image file: {exc}",
            ) from exc
        staged_url = ImageService.save_staged_capture(processed, raw_bytes=raw_bytes)
        llm_image_bytes = processed.jpeg_bytes
        image_meta = {
            "width": processed.width,
            "height": processed.height,
            "size_kb": processed.size_kb,
            "mime_type": processed.mime_type,
        }

    lang = "de" if target_language == "de" else "en"
    outcome = await LLMService.capture_multimodal(
        session=session,
        prompt_text=prompt_text,
        image_bytes=llm_image_bytes,
        mime_type="image/jpeg",
        target_language=lang,  # type: ignore[arg-type]
    )
    return {
        "result": outcome.result.model_dump(),
        "items": [item.model_dump() for item in outcome.items],
        "detections": [det.model_dump() for det in outcome.detections],
        "latency_ms": outcome.latency_ms,
        "prompt_tokens": outcome.prompt_tokens,
        "completion_tokens": outcome.completion_tokens,
        "total_tokens": outcome.total_tokens,
        "job_id": outcome.job_id,
        "provider_used": outcome.provider_used,
        "used_fallback": outcome.used_fallback,
        "warning": outcome.warning,
        "staged_image_url": staged_url,
        "image_meta": image_meta,
    }


@router.post("/ai/jobs", status_code=status.HTTP_202_ACCEPTED)
async def start_ai_capture_job_api(
    image: UploadFile | None = File(default=None),
    webcam_image_base64: str = Form(default=""),
    prompt_text: str = Form(default=""),
    plugin_type: str = Form(default="electronics"),
    storage_location_id: int | None = Form(default=None),
    target_language: str = Form(default="en"),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("item:create")),
) -> dict[str, object]:
    await enforce_plugin_write_access(session, current_user, plugin_type)
    raw_bytes: bytes | None = None
    if image is not None and image.filename:
        data = await image.read()
        if data:
            raw_bytes = data
    elif webcam_image_base64.strip():
        try:
            raw_bytes = ImageService.decode_data_url(webcam_image_base64)
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid base64 image payload: {exc}",
            ) from exc

    if not raw_bytes and not prompt_text.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Provide an image, a text description, or both.",
        )

    staged_url: str | None = None
    processed = None
    llm_image_bytes: bytes | None = None
    if raw_bytes:
        try:
            processed = ImageService.normalize_and_compress(raw_bytes)
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Unsupported or corrupted image file: {exc}",
            ) from exc
        staged_url = ImageService.save_staged_capture(processed, raw_bytes=raw_bytes)
        llm_image_bytes = processed.jpeg_bytes

    lang = "de" if target_language == "de" else "en"
    job = AiJobService.start_job(
        user_id=current_user.id,
        prompt_text=prompt_text,
        storage_location_id=storage_location_id,
        target_language=lang,  # type: ignore[arg-type]
        staged_image_url=staged_url,
        image_meta=processed,
        image_bytes=llm_image_bytes,
    )
    return job.to_public_dict()


@router.get("/ai/jobs/{job_id}")
async def get_ai_capture_job_api(
    job_id: str,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> dict[str, object]:
    job = await AiJobService.get_or_restore_job(session, job_id, current_user.id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"AI job {job_id} not found")
    return job.to_public_dict()


@router.post("/ai/jobs/{job_id}/cancel")
async def cancel_ai_capture_job_api(
    job_id: str,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("item:create")),
) -> dict[str, object]:
    job = await AiJobService.cancel_job(job_id, user_id=current_user.id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"AI job {job_id} not found")
    await AiJobService.clear_persisted_session_for_user(session, current_user.id)
    return job.to_public_dict()


def _serialize_location(loc: StorageLocation, crumbs: dict[int, str]) -> dict[str, object]:
    ht = InventoryService.coerce_hierarchy_type(loc.hierarchy_type) or LocationHierarchyType.CABINET
    hw = loc.hardware_config or {}
    return {
        "id": loc.id,
        "code": loc.code,
        "name": loc.name,
        "parent_id": loc.parent_id,
        "breadcrumb": crumbs.get(loc.id or 0, loc.name),
        "description": loc.description,
        "image_path": loc.image_path,
        "location_type": (loc.location_type or LocationType.STANDARD).value,
        "hierarchy_type": ht.value,
        "custom_type_label": loc.custom_type_label,
        "visual_bbox": loc.visual_bbox,
        "pbl_mapped": bool(hw.get("box") or hw.get("leds")),
        "led_color": hw.get("color") or "#00e5ff",
        "collection_annotations": list(loc.collection_annotations or []),
    }


@router.get("/locations")
async def list_locations_api(
    session: AsyncSession = Depends(get_session),
    _current_user: CurrentUserContext = Depends(get_current_user),
) -> list[dict[str, object]]:
    locs = await InventoryService.list_locations(session)
    crumbs = await InventoryService.build_location_breadcrumbs(session)
    return [_serialize_location(loc, crumbs) for loc in locs]


@router.post("/locations", status_code=status.HTTP_201_CREATED)
async def create_location_api(
    body: LocationCreate,
    session: AsyncSession = Depends(get_session),
    _current_user: CurrentUserContext = Depends(require_permission("location:manage")),
) -> dict[str, object]:
    try:
        loc = await InventoryService.create_location(
            session,
            name=body.name,
            parent_id=body.parent_id,
            description=body.description,
            location_type=body.location_type,
            hierarchy_type=body.hierarchy_type,
            custom_type_label=body.custom_type_label,
            visual_bbox=body.visual_bbox,
        )
    except ValueError as exc:
        code = 404 if "not found" in str(exc).lower() else 400
        raise HTTPException(status_code=code, detail=str(exc)) from exc
    crumbs = await InventoryService.build_location_breadcrumbs(session)
    return _serialize_location(loc, crumbs)


@router.put("/locations/{location_id}")
async def update_location_api(
    location_id: int,
    body: LocationUpdate,
    session: AsyncSession = Depends(get_session),
    _current_user: CurrentUserContext = Depends(require_permission("location:manage")),
) -> dict[str, object]:
    try:
        loc = await InventoryService.update_location(
            session,
            location_id,
            name=body.name,
            parent_id=body.parent_id,
            description=body.description,
            location_type=body.location_type,
            hierarchy_type=body.hierarchy_type,
            custom_type_label=body.custom_type_label,
            visual_bbox=body.visual_bbox,
            clear_visual_bbox=body.clear_visual_bbox,
        )
    except ValueError as exc:
        code = 404 if ("not found" in str(exc).lower() and str(location_id) in str(exc)) else 400
        raise HTTPException(status_code=code, detail=str(exc)) from exc
    crumbs = await InventoryService.build_location_breadcrumbs(session)
    return _serialize_location(loc, crumbs)


@router.put("/locations/{location_id}/bbox")
async def update_location_bbox_api(
    location_id: int,
    body: VisualBBoxPayload,
    session: AsyncSession = Depends(get_session),
    _current_user: CurrentUserContext = Depends(require_permission("location:manage")),
) -> dict[str, object]:
    try:
        loc = await InventoryService.update_location_visual_bbox(session, location_id, body)
    except ValueError as exc:
        code = 404 if "not found" in str(exc).lower() else 400
        raise HTTPException(status_code=code, detail=str(exc)) from exc
    crumbs = await InventoryService.build_location_breadcrumbs(session)
    return {"ok": True, "location": _serialize_location(loc, crumbs)}


@router.delete("/locations/{location_id}/bbox")
async def clear_location_bbox_api(
    location_id: int,
    session: AsyncSession = Depends(get_session),
    _current_user: CurrentUserContext = Depends(require_permission("location:manage")),
) -> dict[str, object]:
    try:
        loc = await InventoryService.update_location_visual_bbox(session, location_id, None)
    except ValueError as exc:
        code = 404 if "not found" in str(exc).lower() else 400
        raise HTTPException(status_code=code, detail=str(exc)) from exc
    crumbs = await InventoryService.build_location_breadcrumbs(session)
    return {"ok": True, "location": _serialize_location(loc, crumbs)}


@router.put("/locations/{location_id}/bboxes/batch")
async def batch_update_location_bboxes_api(
    location_id: int,
    body: CabinetBBoxBatchRequest,
    session: AsyncSession = Depends(get_session),
    _current_user: CurrentUserContext = Depends(require_permission("location:manage")),
) -> dict[str, object]:
    try:
        result = await InventoryService.batch_update_cabinet_bboxes(
            session,
            location_id,
            body.items,
            clear_unlisted=body.clear_unlisted,
        )
    except ValueError as exc:
        msg = str(exc)
        code = 404 if f"StorageLocation {location_id} not found" in msg else 400
        raise HTTPException(status_code=code, detail=msg) from exc

    crumbs = await InventoryService.build_location_breadcrumbs(session)
    children_objs: list[StorageLocation] = result["children"]
    child_ids = [int(ch.id) for ch in children_objs if ch.id is not None]
    counts_by_loc: dict[int, int] = {}
    if child_ids:
        count_rows = (
            await session.execute(
                select(ItemStock.storage_location_id, func.count(ItemStock.id))
                .where(ItemStock.storage_location_id.in_(child_ids))
                .group_by(ItemStock.storage_location_id)
            )
        ).all()
        counts_by_loc = {int(lid): int(cnt) for lid, cnt in count_rows if lid is not None}

    serialized_children = []
    for ch in children_objs:
        base = _serialize_location(ch, crumbs)
        base["item_count"] = counts_by_loc.get(int(ch.id or 0), 0)
        serialized_children.append(base)

    return {
        "ok": True,
        "created_count": result["created_count"],
        "updated_count": result["updated_count"],
        "unlinked_count": result["unlinked_count"],
        "children": serialized_children,
    }


@router.post("/locations/{location_id}/generate-grid", status_code=status.HTTP_201_CREATED)
async def generate_location_grid_api(
    location_id: int,
    body: LocationGridGenerateRequest,
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("location:manage")),
) -> dict[str, object]:
    i18n = get_i18n_service()
    locale = i18n.resolve_locale(request=request, user=current_user.user)
    try:
        created = await InventoryService.generate_location_grid(
            session,
            location_id,
            rows=body.rows,
            cols=body.cols,
            naming_style=body.naming_style,
            prefix=body.prefix,
            child_hierarchy_type=body.child_hierarchy_type,
            gap=body.gap,
            locale=locale,
        )
    except ValueError as exc:
        code = 404 if "not found" in str(exc).lower() else 400
        raise HTTPException(status_code=code, detail=str(exc)) from exc
    crumbs = await InventoryService.build_location_breadcrumbs(session)
    return {
        "ok": True,
        "count": len(created),
        "created": [_serialize_location(ch, crumbs) for ch in created],
    }


@router.post("/locations/{location_id}/annotations", status_code=status.HTTP_201_CREATED)
async def add_collection_annotation_api(
    location_id: int,
    body: CollectionAnnotationRequest,
    session: AsyncSession = Depends(get_session),
    _current_user: CurrentUserContext = Depends(require_permission("location:manage")),
) -> dict[str, object]:
    try:
        ann = await InventoryService.add_collection_annotation(
            session,
            location_id,
            x=body.x,
            y=body.y,
            w=body.w,
            h=body.h,
            item_id=body.item_id,
            label=body.label,
        )
    except ValueError as exc:
        code = 404 if "not found" in str(exc).lower() else 400
        raise HTTPException(status_code=code, detail=str(exc)) from exc
    loc = await session.get(StorageLocation, location_id)
    return {
        "ok": True,
        "annotation": ann,
        "collection_annotations": list(loc.collection_annotations or []) if loc else [ann],
    }


@router.delete("/locations/{location_id}/annotations/{annotation_id}")
async def remove_collection_annotation_api(
    location_id: int,
    annotation_id: str,
    session: AsyncSession = Depends(get_session),
    _current_user: CurrentUserContext = Depends(require_permission("location:manage")),
) -> dict[str, object]:
    try:
        remaining = await InventoryService.remove_collection_annotation(
            session,
            location_id,
            annotation_id,
        )
    except ValueError as exc:
        code = 404 if "not found" in str(exc).lower() else 400
        raise HTTPException(status_code=code, detail=str(exc)) from exc
    return {
        "ok": True,
        "collection_annotations": remaining,
    }


@router.delete("/locations/{location_id}")
async def delete_location_api(
    location_id: int,
    force: bool = Query(default=False),
    session: AsyncSession = Depends(get_session),
    _current_user: CurrentUserContext = Depends(require_permission("location:manage")),
) -> dict[str, object]:
    try:
        return await InventoryService.delete_location(session, location_id, force=force)
    except LocationHasStockError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "message": str(exc),
                "location_id": exc.location_id,
                "stock_count": exc.stock_count,
                "total_quantity": exc.total_quantity,
                "child_count": exc.child_count,
                "descendant_stock_count": exc.descendant_stock_count,
            },
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


async def _resolve_api_locale(
    request: Request,
    session: AsyncSession,
    current_user: CurrentUserContext,
) -> str:
    kiosk_cfg = await SettingsService.get_effective_kiosk_config(session)
    return get_i18n_service().resolve_locale(
        request=request,
        user=current_user.user,
        default_locale_override=kiosk_cfg.kiosk_default_locale,
    )


@router.get("/items")
async def list_items_api(
    request: Request,
    q: str = Query(default=""),
    plugin_type: str | None = Query(default=None),
    class_filter: str | None = Query(default=None, alias="class"),
    category_id: int | None = Query(default=None),
    location_id: int | None = Query(default=None),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> list[dict[str, object]]:
    locale = await _resolve_api_locale(request, session, current_user)
    summaries = await InventoryService.search_items(
        session,
        query=q,
        category_id=category_id,
        location_id=location_id,
        plugin_type=plugin_type,
        class_filter=class_filter,
        locale=locale,
    )
    return [
        {
            "id": s.item.id,
            "code": s.item.code,
            "plugin_type": s.item.plugin_type,
            "name": s.item.name,
            "description": s.item.description,
            "category_path": s.category_path,
            "unit": s.item.unit,
            "total_quantity": s.total_quantity,
            "min_quantity": s.item.min_quantity,
            "restock_status": s.item.restock_status.value,
            "is_low_stock": s.is_low_stock,
            "attributes": s.item.attributes,
        }
        for s in summaries
    ]


@router.post("/items", status_code=status.HTTP_201_CREATED)
async def create_item_api(
    body: ItemCreateRequest,
    background_tasks: BackgroundTasks,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("item:create")),
) -> dict[str, object]:
    eff_plugin = await enforce_plugin_write_access(session, current_user, body.plugin_type)
    can_approve_cat = current_user.has_permission("ai:approve_category") and body.approve_new_category
    final_image_path = (
        ImageService.finalize_item_image(staged_url=body.staged_image_url)
        if body.staged_image_url
        else None
    )
    crop_path = body.crop_image_path
    if not crop_path and final_image_path and body.bbox and len(body.bbox) == 4:
        ymin, xmin, ymax, xmax = [float(v) for v in body.bbox]
        crop_path = ImageService.save_cropped_preview(
            final_image_path,
            x=xmin,
            y=ymin,
            w=max(0.02, xmax - xmin),
            h=max(0.02, ymax - ymin),
        )
    try:
        item = await InventoryService.create_item(
            session,
            name=body.name,
            user_id=current_user.id,
            plugin_type=eff_plugin,
            description=body.description,
            category_id=body.category_id,
            category_slug=body.category_slug,
            category_path=body.category_path,
            suggested_category_en=body.suggested_category_en,
            suggested_category_de=body.suggested_category_de,
            allow_create_category=can_approve_cat,
            unit=body.unit,
            min_quantity=body.min_quantity,
            storage_location_id=body.storage_location_id,
            initial_quantity=body.initial_quantity,
            fill_level=body.fill_level,
            attributes=body.attributes,
            image_path=final_image_path,
            crop_image_path=crop_path,
            preview_mode=body.preview_mode,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    summary = await InventoryService.get_item_summary(session, item.id or 0)

    eff_partlens = await SettingsService.get_effective_partlens_config(session)
    if (
        eff_partlens.enabled
        and current_user.has_permission("dataset:contribute")
        and body.contribute_to_partlens
        and item.image_path
        and item.id is not None
    ):
        cat_list = (
            [p.strip() for p in summary.category_path.split("›") if p.strip()]
            if summary and summary.category_path
            else (body.category_path or ["Electronics"])
        )
        payload = PartLensSyncService.build_ingest_payload(
            plugin_type=item.plugin_type,
            verified_by_user=current_user.username,
            item_name=item.name,
            category_path=cat_list,
            ocr_text=body.ocr_text,
            attributes=item.attributes or {},
        )
        background_tasks.add_task(
            PartLensSyncService.export_verified_sample,
            item_id=item.id,
            image_url=item.image_path,
            payload=payload,
        )

    return {
        "id": item.id,
        "code": item.code,
        "name": item.name,
        "plugin_type": item.plugin_type,
        "category_id": item.category_id,
        "image_path": item.image_path,
        "crop_image_path": item.crop_image_path,
        "preview_mode": (item.preview_mode or ItemPreviewMode.FOOTPRINT).value,
        "effective_thumb_url": summary.effective_thumb_url if summary else item.image_path,
        "total_quantity": summary.total_quantity if summary else 0.0,
        "restock_status": item.restock_status.value,
        "attributes": item.attributes,
    }


@router.put("/items/{item_id}")
@router.patch("/items/{item_id}")
async def update_item_api(
    item_id: int,
    body: ItemUpdateRequest,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(
        require_any_permission("item:update", "location:manage")
    ),
) -> dict[str, object]:
    await _enforce_existing_item_write_access(session, current_user, item_id)
    can_approve_cat = current_user.has_permission("ai:approve_category") and body.approve_new_category
    try:
        item = await InventoryService.update_item(
            session,
            item_id,
            name=body.name,
            description=body.description,
            category_id=body.category_id,
            category_slug=body.category_slug,
            category_path=body.category_path,
            suggested_category_en=body.suggested_category_en,
            suggested_category_de=body.suggested_category_de,
            allow_create_category=can_approve_cat,
            unit=body.unit,
            min_quantity=body.min_quantity,
            attributes=body.attributes,
            preview_mode=body.preview_mode,
        )
    except ValueError as exc:
        code = 404 if "not found" in str(exc).lower() else 400
        raise HTTPException(status_code=code, detail=str(exc)) from exc
    summary = await InventoryService.get_item_summary(session, item_id)
    return {
        "id": item.id,
        "code": item.code,
        "name": item.name,
        "description": item.description,
        "category_id": item.category_id,
        "category_path": summary.category_path if summary else "",
        "unit": item.unit,
        "min_quantity": item.min_quantity,
        "preview_mode": (item.preview_mode or ItemPreviewMode.FOOTPRINT).value,
        "crop_image_path": item.crop_image_path,
        "effective_thumb_url": summary.effective_thumb_url if summary else item.image_path,
        "total_quantity": summary.total_quantity if summary else 0.0,
        "restock_status": item.restock_status.value,
        "attributes": item.attributes,
    }


@router.post("/items/{item_id}/preview-mode")
async def set_item_preview_mode_api(
    item_id: int,
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(
        require_any_permission("item:update", "location:manage")
    ),
) -> dict[str, object]:
    await _enforce_existing_item_write_access(session, current_user, item_id)
    raw_body = await request.json()
    mode_str = str((raw_body or {}).get("preview_mode") or "FOOTPRINT").strip().upper()
    try:
        mode = ItemPreviewMode(mode_str)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid preview_mode '{mode_str}'.") from exc
    try:
        item = await InventoryService.set_item_preview_mode(session, item_id, mode)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    summary = await InventoryService.get_item_summary(session, item_id)
    return {
        "ok": True,
        "id": item.id,
        "preview_mode": item.preview_mode.value,
        "effective_thumb_url": summary.effective_thumb_url if summary else item.image_path,
    }


@router.delete("/items/{item_id}")
async def delete_item_api(
    item_id: int,
    reason: str | None = Query(default=None),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("item:delete")),
) -> dict[str, object]:
    item = await _enforce_existing_item_write_access(session, current_user, item_id)
    if item.deleted_at is not None:
        raise HTTPException(status_code=404, detail=f"Item #{item_id} not found.")
    try:
        res = await InventoryService.soft_delete_item(
            session,
            item_id,
            user_id=current_user.id,
            reason=reason,
        )
        return {"ok": True, **res}
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/items/{item_id}/restore")
async def restore_item_api(
    item_id: int,
    reason: str | None = Query(default=None),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("item:restore")),
) -> dict[str, object]:
    item = await session.get(Item, item_id)
    if item is None or item.deleted_at is None:
        raise HTTPException(status_code=404, detail=f"Deleted item #{item_id} not found.")
    if not current_user.can_access_plugin(item.plugin_type):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Missing required permission: plugin:{item.plugin_type}",
        )
    restored = await InventoryService.restore_item(
        session,
        item_id,
        user_id=current_user.id,
        reason=reason,
    )
    return {
        "ok": True,
        "id": restored.id,
        "code": restored.code,
        "name": restored.name,
        "plugin_type": restored.plugin_type,
    }


@router.delete("/items/{item_id}/purge")
async def purge_item_api(
    item_id: int,
    reason: str | None = Query(default=None),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("item:purge")),
) -> dict[str, object]:
    item = await session.get(Item, item_id)
    if item is None or item.deleted_at is None:
        raise HTTPException(status_code=404, detail=f"Deleted item #{item_id} not found.")
    if not current_user.can_access_plugin(item.plugin_type):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Missing required permission: plugin:{item.plugin_type}",
        )
    try:
        res = await InventoryService.purge_item(
            session,
            item_id,
            user_id=current_user.id,
            reason=reason,
        )
        return {"ok": True, **res}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/admin/trash")
async def list_admin_trash_api(
    plugin_type: str | None = Query(default=None),
    action: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(
        require_any_permission("item:restore", "item:purge", "system:admin")
    ),
) -> dict[str, object]:
    allowed: set[str] | None = None
    if not current_user.has_permission("system:admin") and current_user.role.allowed_plugin_types:
        allowed = {str(p).strip().lower() for p in current_user.role.allowed_plugin_types if str(p).strip()}
    deleted_items = await InventoryService.list_deleted_items(
        session,
        plugin_type=plugin_type,
        allowed_plugins=allowed,
    )
    audit_logs = await InventoryService.list_audit_logs(
        session,
        plugin_type=plugin_type,
        action=action,
        allowed_plugins=allowed,
        limit=limit,
    )
    return {
        "deleted_items": [
            {
                **row,
                "deleted_at": row["deleted_at"].isoformat() if row["deleted_at"] else None,
            }
            for row in deleted_items
        ],
        "audit_logs": [
            {
                **row,
                "created_at": row["created_at"].isoformat() if row["created_at"] else None,
            }
            for row in audit_logs
        ],
    }


@router.post("/items/{item_id}/stock")
async def adjust_item_stock_api(
    item_id: int,
    body: StockAdjustRequest,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("stock:adjust")),
) -> dict[str, object]:
    await _enforce_existing_item_write_access(session, current_user, item_id)
    try:
        stock = await InventoryService.adjust_stock(
            session,
            item_id=item_id,
            storage_location_id=body.storage_location_id,
            user_id=current_user.id,
            delta=body.delta,
            set_quantity=body.set_quantity,
            fill_level=body.fill_level,
            reason=body.reason,
            note=body.note,
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    summary = await InventoryService.get_item_summary(session, item_id)
    return {
        "item_id": item_id,
        "storage_location_id": stock.storage_location_id,
        "location_quantity": stock.quantity,
        "total_quantity": summary.total_quantity if summary else stock.quantity,
        "restock_status": summary.item.restock_status.value if summary else "OK",
    }


@router.get("/restock")
async def list_restock_api(
    session: AsyncSession = Depends(get_session),
    _current_user: CurrentUserContext = Depends(get_current_user),
) -> list[dict[str, object]]:
    entries = await RestockService.list_restock_items(session)
    return [
        {
            "item_id": e.summary.item.id,
            "code": e.summary.item.code,
            "name": e.summary.item.name,
            "total_quantity": e.summary.total_quantity,
            "min_quantity": e.summary.item.min_quantity,
            "shortage": e.shortage,
            "restock_status": e.summary.item.restock_status.value,
            "restock_note": e.summary.item.restock_note,
        }
        for e in entries
    ]


@router.post("/restock/{item_id}/status")
async def update_restock_status_api(
    item_id: int,
    body: RestockUpdateRequest,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("restock:manage")),
) -> dict[str, object]:
    await _enforce_existing_item_write_access(session, current_user, item_id)
    try:
        item = await RestockService.update_status(
            session,
            item_id=item_id,
            restock_status=body.restock_status,
            restock_note=body.restock_note,
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {
        "item_id": item.id,
        "restock_status": item.restock_status.value,
        "restock_note": item.restock_note,
    }


@router.post("/restock/{item_id}/receive")
async def receive_restock_api(
    item_id: int,
    body: RestockReceiveRequest,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("restock:manage")),
) -> dict[str, object]:
    await _enforce_existing_item_write_access(session, current_user, item_id)
    try:
        item = await RestockService.receive_stock(
            session,
            item_id=item_id,
            quantity=body.quantity,
            user_id=current_user.id,
            storage_location_id=body.storage_location_id,
            note=body.note,
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    summary = await InventoryService.get_item_summary(session, item_id)
    return {
        "item_id": item.id,
        "total_quantity": summary.total_quantity if summary else 0.0,
        "restock_status": item.restock_status.value,
    }


@router.get("/restock/export.csv")
async def export_restock_csv_api(
    session: AsyncSession = Depends(get_session),
    _current_user: CurrentUserContext = Depends(get_current_user),
) -> Response:
    csv_text = await RestockService.export_csv(session)
    return Response(
        content=csv_text,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="beaker_restock_list.csv"'},
    )


@router.post("/backups/create")
async def create_backup_api(
    _current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> dict[str, object]:
    archive = BackupService.create_backup_archive()
    return {
        "filename": archive.name,
        "size_bytes": archive.stat().st_size,
        "download_url": f"/api/backups/{archive.name}",
    }


@router.get("/backups/{filename}")
async def download_backup_api(
    filename: str,
    _current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> FileResponse:
    resolved = BackupService.resolve_backup_file(filename)
    if resolved is None:
        raise HTTPException(status_code=404, detail="Backup archive not found")
    return FileResponse(
        resolved,
        media_type="application/zip",
        filename=resolved.name,
    )


@router.get("/export/inventory.csv")
async def export_inventory_csv_api(
    session: AsyncSession = Depends(get_session),
    _current_user: CurrentUserContext = Depends(get_current_user),
) -> Response:
    csv_text = await BackupService.export_inventory_csv(session)
    return Response(
        content=csv_text,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="beaker_inventory.csv"'},
    )


@router.get("/export/inventory.json")
async def export_inventory_json_api(
    session: AsyncSession = Depends(get_session),
    _current_user: CurrentUserContext = Depends(get_current_user),
) -> Response:
    json_text = await BackupService.export_inventory_json(session)
    return Response(
        content=json_text,
        media_type="application/json; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="beaker_inventory.json"'},
    )


@router.get("/export/partdb.csv")
@router.get("/export/interchange.csv")
async def export_partdb_csv_api(
    domain: str | None = Query(default=None),
    session: AsyncSession = Depends(get_session),
    _current_user: CurrentUserContext = Depends(get_current_user),
) -> Response:
    csv_text = await BackupService.export_partdb_csv(session, plugin_type=domain)
    return Response(
        content=csv_text,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="beaker_interchange_parts.csv"'},
    )


@router.get("/export/partdb.json")
@router.get("/export/interchange.json")
async def export_partdb_json_api(
    domain: str | None = Query(default=None),
    session: AsyncSession = Depends(get_session),
    _current_user: CurrentUserContext = Depends(get_current_user),
) -> Response:
    json_text = await BackupService.export_partdb_json(session, plugin_type=domain)
    return Response(
        content=json_text,
        media_type="application/json; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="beaker_interchange_parts.json"'},
    )


@router.post("/import/csv/preview")
async def preview_csv_import_api(
    file: UploadFile = File(...),
    _current_user: CurrentUserContext = Depends(require_permission("item:create")),
) -> dict[str, object]:
    raw = await file.read()
    staged = BackupService.stage_csv_preview(raw, filename=file.filename or "import.csv")
    return {
        "token": staged.token,
        "filename": staged.filename,
        "headers": staged.headers,
        "suggested_mapping": staged.suggested_mapping,
        "sample_rows": staged.sample_rows,
        "total_rows": len(staged.all_rows),
    }


@router.post("/import/csv/confirm")
async def confirm_csv_import_api(
    body: CsvMappingConfirmRequest,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("item:create")),
) -> dict[str, int]:
    try:
        return await BackupService.execute_staged_csv_import(
            session,
            token=body.token,
            mapping=body.mapping,
            user_id=current_user.id,
            default_location_id=body.default_location_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# --------------------------------------------------------------------------
# Admin & Runtime Configuration Endpoints (Module H)
# --------------------------------------------------------------------------
@router.get("/admin/settings")
async def get_admin_settings_api(
    session: AsyncSession = Depends(get_session),
    _current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> dict[str, object]:
    return await SettingsService.get_public_admin_snapshot(session)


@router.post("/admin/settings")
async def update_admin_settings_api(
    body: GenericSettingsUpdateRequest,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> dict[str, object]:
    try:
        await SettingsService.update_many(session, body.settings, user_id=current_user.id)
    except ImmutableSettingError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return await SettingsService.get_public_admin_snapshot(session)


@router.post("/admin/settings/llm")
async def update_llm_settings_api(
    body: LLMSettingsUpdateRequest,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> dict[str, object]:
    await SettingsService.save_llm_provider_settings(
        session,
        provider=body.provider,
        base_url=body.base_url.strip(),
        model=body.model.strip(),
        api_key=body.api_key,
        clear_api_key=body.clear_api_key,
        verify_ssl=body.verify_ssl,
        user_id=current_user.id,
    )
    return await SettingsService.get_public_admin_snapshot(session)


@router.post("/admin/llm/models")
async def list_llm_provider_models_api(
    request: Request,
    body: LLMModelsQueryRequest,
    session: AsyncSession = Depends(get_session),
    _current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> dict[str, object]:
    outcome = await LLMService.list_provider_models(
        session,
        provider=body.provider,
        base_url=body.base_url,
        api_key=body.api_key,
        preferred_model=body.preferred_model,
        verify_ssl=body.verify_ssl,
        self_origin=str(request.base_url),
    )
    profiles = await SettingsService.get_all_llm_profiles_public(session)
    return {
        "provider": outcome.provider,
        "models": outcome.models,
        "selected_model": outcome.selected_model,
        "source": outcome.source,
        "message": outcome.message,
        "profile": profiles.get(outcome.provider, {}),
    }


@router.post("/admin/settings/kiosk")
async def update_kiosk_settings_api(
    body: KioskSettingsUpdateRequest,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> dict[str, object]:
    theme_loader = get_theme_loader_service()
    raw_choice = body.kiosk_default_theme.strip().lower()
    if not theme_loader.is_valid_theme_choice(raw_choice):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unknown theme '{body.kiosk_default_theme}'. Reload custom themes first.",
        )
    updates: dict[str, Any] = {
        "label.default_format": body.label_default_format,
        "kiosk.default_theme": raw_choice,
        "kiosk.default_locale": body.kiosk_default_locale,
        "kiosk.auto_logout_seconds": body.kiosk_auto_logout_seconds,
        "kiosk.force_touch_mode": body.kiosk_force_touch_mode,
    }
    if body.kiosk_rfid_enabled is not None:
        updates["kiosk.rfid_enabled"] = body.kiosk_rfid_enabled
    if body.auth_allow_guest is not None:
        updates["auth.allow_guest"] = body.auth_allow_guest
    if body.wiki_sync_interval_seconds is not None:
        updates["wiki_sync_interval_seconds"] = max(0, min(86400, int(body.wiki_sync_interval_seconds)))
    if body.system_timezone is not None:
        updates["system.timezone"] = SettingsService.normalize_timezone(
            body.system_timezone, fallback="auto"
        )
    await SettingsService.update_many(
        session,
        updates,
        user_id=current_user.id,
    )
    return await SettingsService.get_public_admin_snapshot(session)


@router.post("/admin/llm/test")
async def test_llm_connection_api(
    request: Request,
    body: LLMConnectionTestRequest,
    session: AsyncSession = Depends(get_session),
    _current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> dict[str, object]:
    outcome = await LLMService.test_connection(
        session,
        provider=body.provider,
        base_url=body.base_url,
        model=body.model,
        api_key=body.api_key,
        verify_ssl=body.verify_ssl,
        self_origin=str(request.base_url),
    )
    return {
        "ok": outcome.ok,
        "provider": outcome.provider,
        "model": outcome.model,
        "latency_ms": outcome.latency_ms,
        "message": outcome.message,
        "sample_name": outcome.sample_name,
    }


@router.get("/admin/categories")
async def list_admin_categories_api(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(
        require_any_permission("location:manage", "ai:approve_category", "system:admin")
    ),
) -> list[dict[str, object]]:
    locale = await _resolve_api_locale(request, session, current_user)
    stats = await InventoryService.list_categories_with_stats(session, locale=locale)
    return [
        {
            "id": v.category.id,
            "slug": v.category.slug,
            "plugin_type": v.category.plugin_type,
            "name": v.category.display_name("en"),
            "display_name": v.display_name,
            "name_en": v.category.name_en,
            "name_de": v.category.name_de,
            "aliases": v.category.aliases or [],
            "is_system": v.category.is_system,
            "missing_translation": v.missing_translation,
            "missing_lang": v.missing_lang,
            "parent_id": v.category.parent_id,
            "path": v.path_en_str,
            "display_path": v.path_str,
            "path_en": v.path_en_str,
            "path_de": v.path_de_str,
            "item_count": v.item_count,
            "child_count": v.child_count,
        }
        for v in stats
    ]


@router.post("/admin/categories/{category_id}/rename")
async def rename_category_api(
    category_id: int,
    body: CategoryRenameRequest,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(
        require_any_permission("location:manage", "ai:approve_category", "system:admin")
    ),
) -> dict[str, object]:
    existing_cat = await session.get(Category, category_id)
    if existing_cat is not None:
        await enforce_plugin_write_access(session, current_user, existing_cat.plugin_type)
    try:
        cat = await InventoryService.rename_category(
            session,
            category_id=category_id,
            new_name=body.name,
            name_en=body.name_en,
            name_de=body.name_de,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return {
        "id": cat.id,
        "slug": cat.slug,
        "name": cat.display_name("en"),
        "name_en": cat.name_en,
        "name_de": cat.name_de,
        "missing_translation": cat.has_missing_translation,
        "parent_id": cat.parent_id,
    }


@router.post("/admin/categories/auto-translate")
async def auto_translate_categories_api(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(
        require_any_permission("location:manage", "ai:approve_category", "system:admin")
    ),
) -> dict[str, object]:
    locale = await _resolve_api_locale(request, session, current_user)
    target_lang = "de" if locale.startswith("de") else "en"
    return await LLMService.auto_translate_missing_categories(session, lang=target_lang)


@router.post("/admin/categories/merge")
async def merge_categories_api(
    body: CategoryMergeRequest,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(
        require_any_permission("location:manage", "ai:approve_category", "system:admin")
    ),
) -> dict[str, int]:
    src_cat = await session.get(Category, body.source_category_id)
    if src_cat is not None:
        await enforce_plugin_write_access(session, current_user, src_cat.plugin_type)
    try:
        return await InventoryService.merge_categories(
            session,
            source_category_id=body.source_category_id,
            target_category_id=body.target_category_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("/admin/categories/move")
async def move_category_api(
    body: CategoryMoveRequest,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(
        require_any_permission("location:manage", "ai:approve_category", "system:admin")
    ),
) -> dict[str, object]:
    target_cat = await session.get(Category, body.category_id)
    if target_cat is not None:
        await enforce_plugin_write_access(session, current_user, target_cat.plugin_type)
    try:
        cat = await InventoryService.move_category(
            session,
            category_id=body.category_id,
            new_parent_id=body.new_parent_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return {"id": cat.id, "name": cat.name, "parent_id": cat.parent_id}


@router.get("/admin/ai-usage")
async def get_admin_ai_usage_api(
    session: AsyncSession = Depends(get_session),
    _current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> dict[str, object]:
    return await LLMService.get_usage_telemetry(session)


@router.get("/admin/themes")
async def list_admin_themes_api(
    _current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> dict[str, object]:
    loader = get_theme_loader_service()
    return {
        "builtin": [t.to_dict() for t in loader.builtin_themes()],
        "custom": [t.to_dict() for t in loader.get_custom_themes()],
        "custom_themes_dir": str(loader.settings.custom_themes_dir),
    }


@router.post("/admin/themes/reload")
async def reload_admin_themes_api(
    _current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> dict[str, object]:
    loader = get_theme_loader_service()
    custom = loader.reload_themes()
    return {
        "reloaded": True,
        "count": len(custom),
        "builtin": [t.to_dict() for t in loader.builtin_themes()],
        "custom": [t.to_dict() for t in custom],
    }


@router.post("/admin/settings/appearance")
async def update_appearance_settings_api(
    body: AppearanceSettingsUpdateRequest,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> dict[str, object]:
    theme_loader = get_theme_loader_service()
    updates: dict[str, object] = {}
    if body.kiosk_default_theme is not None:
        raw_choice = body.kiosk_default_theme.strip().lower()
        if not theme_loader.is_valid_theme_choice(raw_choice):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Unknown theme '{body.kiosk_default_theme}'. Reload custom themes first.",
            )
        updates["kiosk.default_theme"] = raw_choice
    if body.guru_meditation_enabled is not None:
        updates["appearance.error_banner_style"] = (
            "guru" if body.guru_meditation_enabled else "standard"
        )
    elif body.error_banner_style is not None:
        updates["appearance.error_banner_style"] = (
            "guru" if body.error_banner_style == "guru" else "standard"
        )
    if updates:
        await SettingsService.update_many(
            session,
            updates,
            user_id=current_user.id,
        )
    return await SettingsService.get_public_admin_snapshot(session)


@router.post("/admin/themes/save")
async def save_custom_theme_api(
    body: CustomThemeSaveRequest,
    _current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> dict[str, object]:
    loader = get_theme_loader_service()
    try:
        created = loader.save_custom_theme(
            name=body.name,
            slug=body.slug,
            base=body.base,
            tokens=body.tokens,
            app_logo=body.app_logo,
            favicon=body.favicon,
            apple_touch_icon=body.apple_touch_icon,
            error_style=body.error_style,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc

    return {
        "saved": True,
        "theme": created.to_dict(),
        "custom": [t.to_dict() for t in loader.get_custom_themes()],
    }


@router.delete("/admin/themes/{theme_id}")
async def delete_custom_theme_api(
    theme_id: str,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> dict[str, object]:
    loader = get_theme_loader_service()
    try:
        deleted = loader.delete_custom_theme(theme_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    except FileNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc

    kiosk_cfg = await SettingsService.get_effective_kiosk_config(session)
    if kiosk_cfg.kiosk_default_theme == deleted.id:
        await SettingsService.update_many(
            session,
            {"kiosk.default_theme": "system"},
            user_id=current_user.id,
        )

    return {
        "deleted": True,
        "theme": deleted.to_dict(),
        "custom": [t.to_dict() for t in loader.get_custom_themes()],
    }


@router.post("/admin/themes/assets")
async def upload_custom_theme_branding_asset_api(
    file: UploadFile = File(...),
    slot: str = Form(default=""),
    _current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> dict[str, object]:
    raw = await file.read(MAX_BRANDING_ASSET_BYTES + 1)
    loader = get_theme_loader_service()
    try:
        return loader.save_branding_asset(
            filename=file.filename or "asset",
            content=raw,
            slot=slot,
        )
    except BrandingAssetTooLargeError as exc:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail=str(exc),
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc


# ---------------------------------------------------------------------------
# Phase 2: Plugin Engine & Extensible Workbench Tools API (SPEC.md Section 8)
# ---------------------------------------------------------------------------


@router.get("/tools")
async def list_workbench_tools_api(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> dict[str, object]:
    kiosk_cfg = await SettingsService.get_effective_kiosk_config(session)
    i18n = get_i18n_service()
    locale = i18n.resolve_locale(
        request=request,
        user=current_user.user,
        default_locale_override=kiosk_cfg.kiosk_default_locale,
    )
    t_fn = i18n.make_translator(locale)
    plugin_states = await SettingsService.get_plugin_states(session)
    disabled_domains = {k for k, v in plugin_states.items() if not v}
    plugins = [
        p for p in get_plugin_loader_service().list_plugins() if plugin_states.get(p.name, True)
    ]
    tools = get_tool_loader_service().list_tools(
        user=current_user,
        disabled_domains=disabled_domains,
    )
    return {
        "plugins": [
            {
                "name": p.name,
                "version": p.version,
                "display_name": (
                    t_fn(p.display_name_key)
                    if p.display_name_key and t_fn(p.display_name_key) != p.display_name_key
                    else p.display_name
                ),
                "icon": p.icon,
                "default_unit": p.default_unit,
                "tools": list(p.tools),
            }
            for p in plugins
        ],
        "tools": [
            {
                "id": b.id,
                "domain": b.domain,
                "name": b.resolve_name(t_fn),
                "description": b.resolve_description(t_fn),
                "icon": b.icon,
                "mode": b.mode,
                "is_custom": b.is_custom,
                "context_categories": list(b.context_categories),
                "permissions": list(b.permissions),
                "execute_url": f"/api/tools/{b.domain}/{b.id}/execute" if b.mode == "python" else None,
            }
            for b in tools
        ],
    }


@router.post("/tools/{domain}/{tool_id}/execute")
async def execute_workbench_tool_api(
    domain: str,
    tool_id: str,
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> dict[str, object]:
    try:
        raw_body = await request.json()
        payload = raw_body if isinstance(raw_body, dict) else {}
    except Exception:
        payload = {}

    kiosk_cfg = await SettingsService.get_effective_kiosk_config(session)
    i18n = get_i18n_service()
    locale = i18n.resolve_locale(
        request=request,
        user=current_user.user,
        default_locale_override=kiosk_cfg.kiosk_default_locale,
    )
    t_fn = i18n.make_translator(locale)
    loader = get_tool_loader_service()

    try:
        result = await loader.execute_tool(
            domain,
            tool_id,
            payload,
            session=session,
            user=current_user,
            locale=locale,
            t=t_fn,
        )
    except ToolNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc
    except ToolPermissionError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(exc),
        ) from exc
    except ToolExecutionError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc

    return {
        "ok": True,
        "domain": domain,
        "tool_id": tool_id,
        "result": result,
    }


@router.post("/admin/tools/reload")
async def reload_plugins_and_tools_api(
    _current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> dict[str, object]:
    from app.services.dashboard_widget_service import get_dashboard_widget_loader_service

    plugins = get_plugin_loader_service().reload_plugins()
    tools = get_tool_loader_service().reload_tools()
    get_dashboard_widget_loader_service().reload_widgets()
    fp_srv = get_footprint_service()
    fp_srv.reload()
    get_i18n_service().reload()
    return {
        "ok": True,
        "plugins_count": len(plugins),
        "tools_count": len(tools),
        "footprints_indexed": fp_srv.total_count,
        "custom_footprints_count": fp_srv.custom_count,
        "plugins": [p.name for p in plugins],
        "tools": [f"{t.domain}/{t.id}" for t in tools],
    }


@router.post("/admin/plugins/import")
async def import_custom_plugin_api(
    file: UploadFile = File(...),
    overwrite: bool = Form(default=True),
    session: AsyncSession = Depends(get_session),
    _current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> dict[str, Any]:
    """Import a custom domain plugin from an uploaded ZIP archive."""
    from app.services.category_resolver_service import CategoryResolverService
    from app.services.dashboard_widget_service import get_dashboard_widget_loader_service
    from app.services.plugin_service import PluginImportError

    raw_bytes = await file.read()
    loader = get_plugin_loader_service()
    try:
        manifest = loader.import_plugin_zip(raw_bytes, overwrite=overwrite)
    except PluginImportError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc

    seeded = await CategoryResolverService.seed_all_plugins(
        session,
        repo_root=get_settings().repo_root,
        custom_plugins_dir=loader.custom_plugins_dir,
    )
    get_tool_loader_service().reload_tools()
    get_dashboard_widget_loader_service().reload_widgets()
    get_footprint_service().reload()
    get_i18n_service().reload()
    return {
        "ok": True,
        "seeded_categories": seeded,
        "plugin": {
            "name": manifest.name,
            "version": manifest.version,
            "display_name": manifest.display_name,
            "is_custom": manifest.is_custom,
        },
    }


@router.get("/admin/plugins/{domain}/export")
async def export_custom_plugin_api(
    domain: str,
    _current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> Response:
    """Download an installed custom plugin as a ZIP archive."""
    from app.services.plugin_service import PluginImportError

    try:
        filename, zip_bytes = get_plugin_loader_service().export_plugin_zip(domain)
    except PluginImportError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    return Response(
        content=zip_bytes,
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


@router.delete("/admin/plugins/{domain}")
async def delete_custom_plugin_api(
    domain: str,
    purge_data: bool = Query(default=False),
    session: AsyncSession = Depends(get_session),
    _current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> dict[str, Any]:
    """Delete an installed custom plugin directory and optionally purge its DB data."""
    from app.services.dashboard_widget_service import get_dashboard_widget_loader_service
    from app.services.plugin_service import PluginImportError

    loader = get_plugin_loader_service()
    try:
        loader.delete_custom_plugin(domain)
        purged = (
            await loader.purge_domain_data(session, domain, allow_active=True)
            if purge_data
            else {"items_deleted": 0, "categories_deleted": 0}
        )
    except PluginImportError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc

    get_tool_loader_service().reload_tools()
    get_dashboard_widget_loader_service().reload_widgets()
    get_footprint_service().reload()
    get_i18n_service().reload()
    return {
        "ok": True,
        "domain": domain.strip().lower(),
        "purge_data": purge_data,
        "purged": purged,
    }


@router.post("/admin/plugins/{domain}/purge")
async def purge_orphaned_plugin_data_api(
    domain: str,
    session: AsyncSession = Depends(get_session),
    _current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> dict[str, Any]:
    """Permanently purge orphaned DB items and categories for a removed custom plugin."""
    from app.services.plugin_service import PluginImportError

    try:
        purged = await get_plugin_loader_service().purge_domain_data(session, domain)
    except PluginImportError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    return {
        "ok": True,
        "domain": domain.strip().lower(),
        "purged": purged,
    }


@router.get("/admin/plugins/{domain}/settings")
async def get_plugin_settings_api(
    domain: str,
    session: AsyncSession = Depends(get_session),
    _current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> dict[str, Any]:
    """Return UI-safe generic settings for a domain plugin (secrets masked)."""
    norm = (domain or "").strip().lower()
    if get_plugin_loader_service().get_plugin(norm) is None:
        raise HTTPException(status_code=404, detail=f"Unknown plugin '{norm}'.")
    fields = await SettingsService.get_plugin_settings_for_ui(session, norm)
    return {"ok": True, "domain": norm, "settings": fields}


@router.put("/admin/plugins/{domain}/settings")
async def update_plugin_settings_api(
    domain: str,
    payload: dict[str, Any],
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> dict[str, Any]:
    """Update generic manifest-declared settings for a domain plugin."""
    norm = (domain or "").strip().lower()
    values = payload.get("values") if isinstance(payload.get("values"), dict) else payload
    clear_keys_raw = payload.get("clear_keys") if isinstance(payload.get("clear_keys"), list) else []
    clear_keys = {str(k).strip() for k in clear_keys_raw if str(k).strip()}
    try:
        await SettingsService.save_plugin_settings(
            session,
            domain=norm,
            values=values,
            clear_keys=clear_keys,
            user_id=current_user.id,
        )
    except ValueError as exc:
        status_code = 404 if "Unknown domain plugin" in str(exc) else 400
        raise HTTPException(status_code=status_code, detail=str(exc)) from exc
    fields = await SettingsService.get_plugin_settings_for_ui(session, norm)
    return {"ok": True, "domain": norm, "settings": fields}


@router.get("/stats", response_model=WorkshopStatisticsResponse)
async def get_workshop_statistics_api(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> WorkshopStatisticsResponse:
    settings = get_settings()
    kiosk_cfg = await SettingsService.get_effective_kiosk_config(session)
    i18n = get_i18n_service()
    locale = i18n.resolve_locale(
        request=request,
        user=current_user.user,
        default_locale_override=kiosk_cfg.kiosk_default_locale,
    )
    t_fn = i18n.make_translator(locale)

    summaries = await InventoryService.search_items(session, locale=locale)
    loc_count = int(
        (await session.execute(select(func.count(StorageLocation.id)))).scalar_one() or 0
    )
    cat_count = int(
        (await session.execute(select(func.count(Category.id)))).scalar_one() or 0
    )
    restock_needed = int(
        (
            await session.execute(
                select(func.count(Item.id)).where(
                    Item.deleted_at.is_(None),
                    Item.restock_status != RestockStatus.OK,
                )
            )
        ).scalar_one()
        or 0
    )

    by_dom_map: dict[str, dict[str, Any]] = {}
    for p in get_plugin_loader_service().list_plugins():
        disp = (
            t_fn(p.display_name_key)
            if p.display_name_key and t_fn(p.display_name_key) != p.display_name_key
            else p.display_name
        )
        by_dom_map[p.name] = {
            "domain": p.name,
            "display_name": disp,
            "items_count": 0,
            "stock_units": 0.0,
            "low_stock_count": 0,
        }

    total_stock = 0.0
    unassigned_total = 0.0
    low_stock_total = 0
    for s in summaries:
        dom = (s.item.plugin_type or "electronics").strip().lower()
        if dom not in by_dom_map:
            by_dom_map[dom] = {
                "domain": dom,
                "display_name": dom.title(),
                "items_count": 0,
                "stock_units": 0.0,
                "low_stock_count": 0,
            }
        bucket = by_dom_map[dom]
        bucket["items_count"] += 1
        bucket["stock_units"] += float(s.total_quantity or 0.0)
        if s.is_low_stock:
            bucket["low_stock_count"] += 1
            low_stock_total += 1
        total_stock += float(s.total_quantity or 0.0)
        unassigned_total += max(0.0, float(s.item.unassigned_quantity or 0.0))

    telemetry = await LLMService.get_usage_telemetry(session)
    fp_srv = get_footprint_service()
    plugin_states = await SettingsService.get_plugin_states(session)
    disabled_domains = {k for k, v in plugin_states.items() if not v}
    active_plugins_cnt = sum(
        1 for p in get_plugin_loader_service().list_plugins() if plugin_states.get(p.name, True)
    )

    return WorkshopStatisticsResponse(
        app=settings.app_name,
        version=settings.app_version,
        total_items=len(summaries),
        total_stock_units=round(total_stock, 3),
        unassigned_units=round(unassigned_total, 3),
        total_locations=loc_count,
        total_categories=cat_count,
        low_stock_items=low_stock_total,
        restock_needed_items=restock_needed,
        footprints_indexed=fp_srv.total_count,
        footprints_with_graphics=fp_srv.image_count,
        custom_footprints_count=fp_srv.custom_count,
        plugins_loaded=active_plugins_cnt,
        tools_loaded=len(
            get_tool_loader_service().list_tools(
                user=current_user,
                disabled_domains=disabled_domains,
            )
        ),
        ai_requests_total=int(telemetry.get("total_requests", 0)),
        ai_tokens_total=int(telemetry.get("total_tokens", 0)),
        by_domain=[DomainInventoryStatSchema(**v) for v in by_dom_map.values()],
    )


@router.get("/admin/settings/schema", response_model=list[SystemSettingItemSchema])
async def list_system_settings_schema_api(
    session: AsyncSession = Depends(get_session),
    _current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> list[SystemSettingItemSchema]:
    from app.services.settings_service import SECRET_MASK

    rows = list(
        (await session.execute(select(SystemSetting).order_by(SystemSetting.key)))
        .scalars()
        .all()
    )
    return [
        SystemSettingItemSchema(
            key=r.key,
            value=SECRET_MASK if r.is_secret else r.value_json,
            is_secret=r.is_secret,
            updated_at=r.updated_at.isoformat() if r.updated_at else None,
        )
        for r in rows
    ]


# ---------------------------------------------------------------------------
# Phase 2 Auth, Kiosk PIN Pad, RBAC Admin, Plugin Manager & PartLens Queue API
# ---------------------------------------------------------------------------


def _serialize_user_role(user: Any, role: Any) -> dict[str, Any]:
    return {
        "id": user.id,
        "username": user.username,
        "display_name": user.display_name,
        "email": user.email,
        "locale": user.locale,
        "role_id": user.role_id,
        "role_name": role.name,
        "is_active": bool(user.is_active),
        "has_password": bool(user.password_hash),
        "has_kiosk_pin": bool(user.kiosk_pin_hash),
        "rfid_uid": user.rfid_uid,
        "has_rfid_badge": bool(user.rfid_uid),
        "oidc_subject": getattr(user, "oidc_subject", None),
        "created_at": user.created_at.isoformat() if getattr(user, "created_at", None) else None,
    }


def _serialize_role(role: Any, user_count: int = 0) -> dict[str, Any]:
    return {
        "id": role.id,
        "name": role.name,
        "description": role.description,
        "permissions": list(role.permissions or []),
        "allowed_plugin_types": list(role.allowed_plugin_types) if role.allowed_plugin_types else None,
        "users_count": user_count,
    }


@router.get("/auth/me")
async def get_auth_me_api(
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> dict[str, Any]:
    settings = get_settings()
    kiosk_cfg = await SettingsService.get_effective_kiosk_config(session)
    guest_allowed = settings.auth_mode == "disabled" or kiosk_cfg.auth_allow_guest
    if not current_user.is_authenticated and not guest_allowed:
        return {
            "auth_mode": settings.auth_mode,
            "guest_allowed": False,
            "is_authenticated": False,
            "auth_method": None,
            "kiosk_session": False,
            "auto_logout_seconds": kiosk_cfg.kiosk_auto_logout_seconds,
            "user": None,
        }
    return {
        "auth_mode": settings.auth_mode,
        "guest_allowed": guest_allowed,
        "is_authenticated": current_user.is_authenticated,
        "auth_method": current_user.auth_method,
        "kiosk_session": current_user.kiosk_session,
        "auto_logout_seconds": kiosk_cfg.kiosk_auto_logout_seconds,
        "user": {
            "id": current_user.id,
            "username": current_user.username,
            "display_name": current_user.display_name,
            "role": current_user.role.name,
            "permissions": list(current_user.role.permissions or []),
            "allowed_plugin_types": (
                list(current_user.role.allowed_plugin_types)
                if current_user.role.allowed_plugin_types
                else None
            ),
        },
    }


@router.post("/auth/setup", status_code=status.HTTP_201_CREATED)
async def complete_initial_setup_api(
    body: AuthSetupRequest,
    response: Response,
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    try:
        ctx = await AuthService.complete_initial_setup(
            session,
            username=body.username,
            display_name=body.display_name or body.username,
            password=body.password,
            kiosk_pin=body.kiosk_pin,
            email=body.email,
            locale=body.locale,
        )
    except SetupAlreadyCompletedError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except AuthError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    AuthService.set_session_cookie(response, username=ctx.username, auth_method="password")
    return {
        "ok": True,
        "user": _serialize_user_role(ctx.user, ctx.role),
    }


@router.post("/auth/login")
async def login_password_api(
    body: AuthLoginRequest,
    response: Response,
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    if get_settings().auth_mode == "disabled":
        ctx = await AuthService.resolve_current_user(session)
        return {"ok": True, "username": ctx.username, "role": ctx.role.name}
    try:
        ctx = await AuthService.authenticate_password(
            session,
            username=body.username,
            password=body.password,
            kiosk_session=body.kiosk_session,
        )
    except InvalidCredentialsError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)) from exc

    AuthService.set_session_cookie(
        response,
        username=ctx.username,
        auth_method="password",
        kiosk_session=body.kiosk_session,
    )
    return {
        "ok": True,
        "username": ctx.username,
        "display_name": ctx.display_name,
        "role": ctx.role.name,
        "auth_method": "password",
    }


@router.post("/auth/pin")
async def login_kiosk_pin_api(
    body: AuthKioskPinRequest,
    request: Request,
    response: Response,
    session: AsyncSession = Depends(get_session),
) -> Any:
    client_key = AuthService.resolve_client_key(request)
    try:
        ctx = await AuthService.authenticate_kiosk_pin(
            session,
            pin=body.pin,
            client_key=client_key,
            username=body.username,
        )
    except PINRateLimitError as exc:
        return JSONResponse(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            headers={"Retry-After": str(exc.retry_after_seconds)},
            content={
                "detail": str(exc),
                "retry_after_seconds": exc.retry_after_seconds,
            },
        )
    except InvalidCredentialsError as exc:
        return JSONResponse(
            status_code=status.HTTP_401_UNAUTHORIZED,
            content={
                "detail": str(exc),
                "attempts_remaining": exc.attempts_remaining,
            },
        )

    AuthService.set_session_cookie(
        response,
        username=ctx.username,
        auth_method="pin",
        kiosk_session=True,
    )
    return {
        "ok": True,
        "username": ctx.username,
        "display_name": ctx.display_name,
        "role": ctx.role.name,
        "auth_method": "pin",
        "auto_logout_seconds": ctx.idle_timeout_seconds,
    }


@router.post("/auth/rfid")
async def login_kiosk_rfid_api(
    body: AuthKioskRfidRequest,
    request: Request,
    response: Response,
    session: AsyncSession = Depends(get_session),
) -> Any:
    if get_settings().auth_mode == "disabled":
        ctx = await AuthService.resolve_current_user(session)
        return {
            "ok": True,
            "username": ctx.username,
            "display_name": ctx.display_name,
            "role": ctx.role.name,
            "auth_method": "disabled",
        }
    client_key = AuthService.resolve_client_key(request)
    try:
        ctx = await AuthService.authenticate_kiosk_rfid(
            session,
            rfid_uid=body.rfid_uid,
            client_key=client_key,
        )
    except RFIDDisabledError as exc:
        return JSONResponse(
            status_code=status.HTTP_403_FORBIDDEN,
            content={
                "detail": str(exc),
                "fallback_to_pin": True,
            },
        )
    except RFIDRateLimitError as exc:
        return JSONResponse(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            headers={"Retry-After": str(exc.retry_after_seconds)},
            content={
                "detail": str(exc),
                "retry_after_seconds": exc.retry_after_seconds,
                "fallback_to_pin": True,
            },
        )
    except InvalidCredentialsError as exc:
        return JSONResponse(
            status_code=status.HTTP_401_UNAUTHORIZED,
            content={
                "detail": str(exc),
                "attempts_remaining": exc.attempts_remaining,
                "fallback_to_pin": True,
            },
        )

    AuthService.set_session_cookie(
        response,
        username=ctx.username,
        auth_method="rfid",
        kiosk_session=True,
    )
    return {
        "ok": True,
        "username": ctx.username,
        "display_name": ctx.display_name,
        "role": ctx.role.name,
        "auth_method": "rfid",
        "auto_logout_seconds": ctx.idle_timeout_seconds,
    }


@router.post("/auth/logout")
async def logout_api(
    response: Response,
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    AuthService.clear_session_cookies(response)
    kiosk_cfg = await SettingsService.get_effective_kiosk_config(session)
    allow_guest = get_settings().auth_mode == "disabled" or kiosk_cfg.auth_allow_guest
    return {
        "ok": True,
        "role": "guest" if allow_guest else None,
        "guest_allowed": allow_guest,
        "redirect": "/" if allow_guest else "/login",
    }


@router.get("/admin/users")
async def list_admin_users_api(
    session: AsyncSession = Depends(get_session),
    _current_user: CurrentUserContext = Depends(
        require_any_permission("user:manage", "system:admin")
    ),
) -> list[dict[str, Any]]:
    pairs = await AuthService.list_users_with_roles(session)
    return [_serialize_user_role(u, r) for u, r in pairs]


@router.post("/admin/users", status_code=status.HTTP_201_CREATED)
async def create_admin_user_api(
    body: AdminUserCreateRequest,
    session: AsyncSession = Depends(get_session),
    _current_user: CurrentUserContext = Depends(
        require_any_permission("user:manage", "system:admin")
    ),
) -> dict[str, Any]:
    try:
        user = await AuthService.create_user(
            session,
            username=body.username,
            display_name=body.display_name or body.username,
            role_id=body.role_id,
            password=body.password,
            kiosk_pin=body.kiosk_pin,
            rfid_uid=body.rfid_uid,
            email=body.email,
            locale=body.locale,
            is_active=body.is_active,
        )
    except AuthError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    from app.models import Role

    role = await session.get(Role, user.role_id)
    assert role is not None
    return _serialize_user_role(user, role)


@router.put("/admin/users/{user_id}")
async def update_admin_user_api(
    user_id: int,
    body: AdminUserUpdateRequest,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(
        require_any_permission("user:manage", "system:admin")
    ),
) -> dict[str, Any]:
    try:
        user = await AuthService.update_user(
            session,
            user_id,
            actor_user_id=current_user.id,
            display_name=body.display_name,
            email=body.email,
            locale=body.locale,
            role_id=body.role_id,
            is_active=body.is_active,
            new_password=body.password,
            new_kiosk_pin=body.kiosk_pin,
            clear_kiosk_pin=body.clear_kiosk_pin,
            new_rfid_uid=body.rfid_uid,
            clear_rfid_uid=body.clear_rfid_uid,
        )
    except AuthError as exc:
        code = 404 if "not found" in str(exc).lower() else 400
        raise HTTPException(status_code=code, detail=str(exc)) from exc

    from app.models import Role

    role = await session.get(Role, user.role_id)
    assert role is not None
    return _serialize_user_role(user, role)


@router.post("/admin/users/{user_id}/toggle-active")
async def toggle_admin_user_active_api(
    user_id: int,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(
        require_any_permission("user:manage", "system:admin")
    ),
) -> dict[str, Any]:
    from app.models import Role, User

    target = await session.get(User, user_id)
    if target is None:
        raise HTTPException(status_code=404, detail=f"User #{user_id} not found.")
    try:
        updated = await AuthService.update_user(
            session,
            user_id,
            actor_user_id=current_user.id,
            is_active=not target.is_active,
        )
    except AuthError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    role = await session.get(Role, updated.role_id)
    assert role is not None
    return _serialize_user_role(updated, role)


@router.post("/admin/users/{user_id}/reset-link")
async def create_admin_user_reset_link_api(
    user_id: int,
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(
        require_any_permission("user:manage", "system:admin")
    ),
) -> dict[str, Any]:
    try:
        token_row, raw_token = await AuthService.create_password_reset_token(
            session,
            user_id=user_id,
            ttl_hours=24,
        )
    except AuthError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    base = str(request.base_url).rstrip("/")
    return {
        "ok": True,
        "user_id": user_id,
        "reset_url": f"{base}/reset-password?token={raw_token}",
        "expires_at": token_row.expires_at.isoformat(),
    }


@router.get("/admin/roles")
async def list_admin_roles_api(
    session: AsyncSession = Depends(get_session),
    _current_user: CurrentUserContext = Depends(
        require_any_permission("role:manage", "user:manage", "system:admin")
    ),
) -> dict[str, Any]:
    pairs = await AuthService.list_roles_with_counts(session)
    return {
        "available_permissions": list(ALL_PERMISSIONS),
        "available_plugins": [p.name for p in get_plugin_loader_service().list_plugins()],
        "roles": [_serialize_role(r, cnt) for r, cnt in pairs],
    }


@router.post("/admin/roles", status_code=status.HTTP_201_CREATED)
async def create_admin_role_api(
    body: AdminRoleCreateRequest,
    session: AsyncSession = Depends(get_session),
    _current_user: CurrentUserContext = Depends(
        require_any_permission("role:manage", "system:admin")
    ),
) -> dict[str, Any]:
    try:
        role = await AuthService.create_role(
            session,
            name=body.name,
            description=body.description,
            permissions=body.permissions,
            allowed_plugin_types=body.allowed_plugin_types,
        )
    except AuthError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _serialize_role(role, 0)


@router.put("/admin/roles/{role_id}")
async def update_admin_role_api(
    role_id: int,
    body: AdminRoleUpdateRequest,
    session: AsyncSession = Depends(get_session),
    _current_user: CurrentUserContext = Depends(
        require_any_permission("role:manage", "system:admin")
    ),
) -> dict[str, Any]:
    fields_set = getattr(body, "model_fields_set", set())
    try:
        role = await AuthService.update_role(
            session,
            role_id,
            description=body.description,
            permissions=body.permissions,
            allowed_plugin_types=body.allowed_plugin_types,
            update_allowed_plugins="allowed_plugin_types" in fields_set,
        )
    except AuthError as exc:
        code = 404 if "not found" in str(exc).lower() else 400
        raise HTTPException(status_code=code, detail=str(exc)) from exc
    return _serialize_role(role, 0)


@router.get("/admin/plugins")
async def list_admin_plugins_api(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> list[dict[str, Any]]:
    locale = await _resolve_api_locale(request, session, current_user)
    t_fn = get_i18n_service().make_translator(locale)
    states = await SettingsService.get_plugin_states(session)
    item_counts_raw = (
        await session.execute(
            select(func.lower(Item.plugin_type), func.count(Item.id))
            .where(Item.deleted_at.is_(None))
            .group_by(func.lower(Item.plugin_type))
        )
    ).all()
    counts_map = {str(k or "").lower(): int(v or 0) for k, v in item_counts_raw}

    out: list[dict[str, Any]] = []
    for p in get_plugin_loader_service().list_plugins():
        disp = (
            t_fn(p.display_name_key)
            if p.display_name_key and t_fn(p.display_name_key) != p.display_name_key
            else p.display_name
        )
        desc = (
            t_fn(p.description_key)
            if p.description_key and t_fn(p.description_key) != p.description_key
            else p.description
        )
        out.append(
            {
                "name": p.name,
                "version": p.version,
                "display_name": disp,
                "description": desc,
                "icon": p.icon,
                "default_unit": p.default_unit,
                "attributes_count": len(p.attributes),
                "tools_count": len(p.tools),
                "items_count": counts_map.get(p.name, 0),
                "enabled": states.get(p.name, True),
            }
        )
    return out


@router.post("/admin/plugins/{domain}/toggle")
async def toggle_admin_plugin_api(
    domain: str,
    body: PluginToggleRequest,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> dict[str, Any]:
    try:
        states = await SettingsService.set_plugin_enabled(
            session,
            domain=domain,
            enabled=body.enabled,
            user_id=current_user.id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "ok": True,
        "domain": domain.strip().lower(),
        "enabled": states.get(domain.strip().lower(), body.enabled),
        "states": states,
    }


@router.get("/admin/partlens")
async def get_admin_partlens_status_api(
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(
        require_any_permission("dataset:contribute", "system:admin")
    ),
) -> dict[str, Any]:
    cfg = await SettingsService.get_effective_partlens_config(session)
    queue = await PartLensSyncService.get_queue_snapshot(session, current_user=current_user)
    return {
        "config": {
            "enabled": cfg.enabled,
            "api_url": cfg.api_url,
            "api_key": cfg.masked_api_key,
            "has_api_key": cfg.has_secret_key,
        },
        "queue": queue,
    }


@router.post("/admin/settings/partlens")
async def update_partlens_settings_api(
    body: PartLensSettingsUpdateRequest,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> dict[str, Any]:
    cfg = await SettingsService.save_partlens_settings(
        session,
        enabled=body.enabled,
        api_url=body.api_url,
        api_key=body.api_key,
        clear_api_key=body.clear_api_key,
        user_id=current_user.id,
    )
    return {
        "ok": True,
        "enabled": cfg.enabled,
        "api_url": cfg.api_url,
        "api_key": cfg.masked_api_key,
        "has_api_key": cfg.has_secret_key,
    }


@router.post("/admin/partlens/test")
async def test_partlens_connection_api(
    body: PartLensConnectionTestRequest,
    session: AsyncSession = Depends(get_session),
    _current_user: CurrentUserContext = Depends(
        require_any_permission("dataset:contribute", "system:admin")
    ),
) -> dict[str, Any]:
    outcome = await PartLensSyncService.test_connection(
        session,
        api_url=body.api_url,
        api_key=body.api_key,
    )
    return {
        "ok": outcome.ok,
        "endpoint": outcome.endpoint,
        "status_code": outcome.status_code,
        "latency_ms": outcome.latency_ms,
        "message": outcome.message,
    }


@router.post("/admin/partlens/retry")
async def retry_partlens_exports_api(
    body: PartLensRetryRequest | None = None,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(
        require_any_permission("dataset:contribute", "system:admin")
    ),
) -> dict[str, Any]:
    stats = await PartLensSyncService.retry_exports(
        session,
        current_user=current_user,
        entry_id=body.entry_id if body else None,
    )
    queue = await PartLensSyncService.get_queue_snapshot(session, current_user=current_user)
    return {
        "ok": True,
        **stats,
        "queue": queue,
    }


@router.get("/admin/settings/oidc")
async def get_oidc_settings_api(
    session: AsyncSession = Depends(get_session),
    _current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> dict[str, Any]:
    cfg = await SettingsService.get_effective_oidc_config(session)
    return {
        "auth_mode": get_settings().auth_mode,
        "is_configured": cfg.is_configured,
        "issuer_url": cfg.issuer_url,
        "client_id": cfg.client_id,
        "client_secret": cfg.masked_client_secret,
        "has_client_secret": cfg.has_client_secret,
        "scopes": cfg.scopes,
        "role_claim": cfg.role_claim,
        "role_map_json": cfg.role_map_json,
        "redirect_uri": cfg.redirect_uri,
        "default_role": cfg.default_role,
    }


@router.post("/admin/settings/oidc")
async def update_oidc_settings_api(
    body: OIDCSettingsUpdateRequest,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> dict[str, Any]:
    try:
        cfg = await SettingsService.save_oidc_settings(
            session,
            issuer_url=body.issuer_url,
            client_id=body.client_id,
            client_secret=body.client_secret,
            clear_client_secret=body.clear_client_secret,
            scopes=body.scopes,
            role_claim=body.role_claim,
            role_map_json=body.role_map_json,
            redirect_uri=body.redirect_uri,
            default_role=body.default_role,
            user_id=current_user.id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return {
        "ok": True,
        "is_configured": cfg.is_configured,
        "issuer_url": cfg.issuer_url,
        "client_id": cfg.client_id,
        "client_secret": cfg.masked_client_secret,
        "has_client_secret": cfg.has_client_secret,
        "scopes": cfg.scopes,
        "role_claim": cfg.role_claim,
        "role_map_json": cfg.role_map_json,
        "redirect_uri": cfg.redirect_uri,
        "default_role": cfg.default_role,
    }


@router.get("/admin/settings/kicad")
async def get_kicad_settings_api(
    session: AsyncSession = Depends(get_session),
    _current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> dict[str, Any]:
    cfg = await SettingsService.get_effective_kicad_config(session)
    return {
        "enabled": cfg.enabled,
        "library_name": cfg.library_name,
        "api_token": cfg.masked_api_token,
        "has_api_token": cfg.has_api_token,
    }


@router.post("/admin/settings/kicad")
async def update_kicad_settings_api(
    body: KiCadSettingsUpdateRequest,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> dict[str, Any]:
    cfg = await SettingsService.save_kicad_settings(
        session,
        enabled=body.enabled,
        library_name=body.library_name,
        api_token=body.api_token,
        clear_api_token=body.clear_api_token,
        generate_new_token=body.generate_new_token,
        user_id=current_user.id,
    )
    return {
        "ok": True,
        "enabled": cfg.enabled,
        "library_name": cfg.library_name,
        "api_token": cfg.masked_api_token,
        "has_api_token": cfg.has_api_token,
    }
