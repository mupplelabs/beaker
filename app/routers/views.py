from __future__ import annotations

import json
import uuid
from pathlib import Path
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
    UploadFile,
)
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import get_session
from app.models import Item, ItemStock, RestockStatus, StorageLocation, TransactionReason
from app.services import (
    BackupService,
    CurrentUserContext,
    ImageService,
    InventoryService,
    LLMService,
    PartLensSyncService,
    ProcessedCaptureImage,
    QrService,
    RestockService,
    SettingsService,
    get_current_user,
    get_footprint_service,
    get_i18n_service,
    require_any_permission,
    require_permission,
)
from app.services.backup_service import IMPORTABLE_FIELDS
from app.services.i18n_service import LOCALE_COOKIE_NAME

router = APIRouter(tags=["views"])

_settings = get_settings()
templates = Jinja2Templates(directory=str(_settings.repo_root / "app" / "templates"))


def _format_qty(val: float | int | None) -> str:
    if val is None:
        return "0"
    f = float(val)
    if f.is_integer():
        return str(int(f))
    return f"{f:.2f}".rstrip("0").rstrip(".")


templates.env.filters["qty"] = _format_qty


async def _base_context(
    request: Request,
    session: AsyncSession,
    current_user: CurrentUserContext,
    active_nav: str = "dashboard",
    **extra: Any,
) -> dict[str, Any]:
    settings = get_settings()
    kiosk_cfg = await SettingsService.get_effective_kiosk_config(session)
    i18n = get_i18n_service()
    locale = i18n.resolve_locale(
        request=request,
        user=current_user.user,
        default_locale_override=kiosk_cfg.kiosk_default_locale,
    )
    t_fn = i18n.make_translator(locale)
    restock_entries = await RestockService.list_restock_items(session)
    total_items_q = (await session.execute(select(func.count(Item.id)))).scalar_one()
    elec_items_q = (
        await session.execute(
            select(func.count(Item.id)).where(Item.plugin_type == "electronics")
        )
    ).scalar_one()
    total_bins_q = (await session.execute(select(func.count(StorageLocation.id)))).scalar_one()
    fp_srv = get_footprint_service()
    can_access_admin = current_user.has_any_permission(
        "system:admin",
        "location:manage",
        "ai:approve_category",
    )
    ctx: dict[str, Any] = {
        "request": request,
        "current_user": current_user,
        "locale": locale,
        "t": t_fn,
        "i18n_json": json.dumps(i18n.get_client_dictionary(locale), ensure_ascii=False),
        "settings": settings,
        "kiosk_cfg": kiosk_cfg,
        "can_access_admin": can_access_admin,
        "active_nav": active_nav,
        "restock_count": len(restock_entries),
        "global_item_count": int(total_items_q or 0),
        "electronics_item_count": int(elec_items_q or 0),
        "global_bin_count": int(total_bins_q or 0),
        "footprint_total": fp_srv.total_count,
        "footprint_images": fp_srv.image_count,
    }
    ctx.update(extra)
    return ctx


async def _build_location_master_detail_data(
    session: AsyncSession,
    selected_id: int | None = None,
    *,
    require_selected: bool = False,
) -> dict[str, Any]:
    locations = await InventoryService.list_locations(session)
    loc_crumbs = await InventoryService.build_location_breadcrumbs(session)

    count_rows = (
        await session.execute(
            select(ItemStock.storage_location_id, func.count(ItemStock.id)).group_by(
                ItemStock.storage_location_id
            )
        )
    ).all()
    counts_by_loc = {int(lid): int(cnt) for lid, cnt in count_rows if lid is not None}

    children_map: dict[int | None, list[StorageLocation]] = {}
    by_id: dict[int, StorageLocation] = {}
    for loc in locations:
        if loc.id is not None:
            by_id[loc.id] = loc
        children_map.setdefault(loc.parent_id, []).append(loc)
    for bucket in children_map.values():
        bucket.sort(key=lambda x: x.name.lower())

    tree_nodes: list[dict[str, Any]] = []
    visited: set[int] = set()

    def _walk(parent_id: int | None, depth: int) -> None:
        for node in children_map.get(parent_id, []):
            if node.id is None or node.id in visited:
                continue
            visited.add(node.id)
            kids = children_map.get(node.id, [])
            tree_nodes.append(
                {
                    "loc": node,
                    "depth": depth,
                    "has_children": bool(kids),
                    "item_count": counts_by_loc.get(node.id, 0),
                }
            )
            _walk(node.id, depth + 1)

    _walk(None, 0)
    # Include any orphaned nodes defensively
    for loc in locations:
        if loc.id is not None and loc.id not in visited:
            tree_nodes.append(
                {
                    "loc": loc,
                    "depth": 0,
                    "has_children": False,
                    "item_count": counts_by_loc.get(loc.id, 0),
                }
            )

    selected_loc: StorageLocation | None = None
    if selected_id is not None:
        selected_loc = by_id.get(selected_id)
        if selected_loc is None and require_selected:
            raise HTTPException(status_code=404, detail="Storage location not found")
    if selected_loc is None and tree_nodes and not require_selected:
        selected_loc = tree_nodes[0]["loc"]

    child_locs: list[StorageLocation] = []
    stock_rows: list[Any] = []
    qr_svg = ""
    recent_tx: list[Any] = []
    breadcrumb = ""
    if selected_loc is not None and selected_loc.id is not None:
        sid = selected_loc.id
        breadcrumb = loc_crumbs.get(sid, selected_loc.name)
        child_locs = children_map.get(sid, [])
        stock_rows = await InventoryService.get_location_stocks(session, sid)
        qr_svg = QrService.generate_svg(selected_loc.code or f"BKR:LOC:{sid}", box_size=6, border=2)
        recent_tx = await InventoryService.list_recent_transactions(session, limit=8, location_id=sid)

    return {
        "locations": locations,
        "loc_crumbs": loc_crumbs,
        "counts_by_loc": counts_by_loc,
        "tree_nodes": tree_nodes,
        "location": selected_loc,
        "selected_location_id": selected_loc.id if selected_loc else None,
        "breadcrumb": breadcrumb,
        "child_locations": child_locs,
        "stock_rows": stock_rows,
        "qr_svg": qr_svg,
        "recent_transactions": recent_tx,
    }


async def _save_upload(upload: UploadFile | None, prefix: str = "img") -> str | None:
    if upload is None or not upload.filename:
        return None
    raw = await upload.read()
    if not raw:
        return None
    suffix = Path(upload.filename).suffix.lower()
    if suffix not in (".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg"):
        suffix = ".jpg"
    settings = get_settings()
    settings.uploads_dir.mkdir(parents=True, exist_ok=True)
    safe_name = f"{prefix}_{uuid.uuid4().hex[:12]}{suffix}"
    dest = settings.uploads_dir / safe_name
    dest.write_bytes(raw)
    return f"/uploads/{safe_name}"


@router.get("/lang/{locale}")
async def switch_language_redirect(
    locale: str,
    next_url: str = Query(default="/", alias="next"),
    _current_user: CurrentUserContext = Depends(get_current_user),
) -> RedirectResponse:
    i18n = get_i18n_service()
    normalized = i18n.normalize_locale(locale) or "en"
    target = next_url if next_url.startswith("/") else "/"
    resp = RedirectResponse(url=target, status_code=303)
    resp.set_cookie(
        key=LOCALE_COOKIE_NAME,
        value=normalized,
        max_age=60 * 60 * 24 * 365,
        httponly=False,
        samesite="lax",
    )
    return resp


@router.get("/omni-search", response_class=HTMLResponse)
async def omni_search_htmx(
    request: Request,
    q: str = Query(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> HTMLResponse:
    clean_q = q.strip()
    matched_locations: list[StorageLocation] = []
    matched_items: list[Any] = []
    loc_crumbs: dict[int, str] = {}

    if clean_q:
        all_locs = await InventoryService.list_locations(session)
        loc_crumbs = await InventoryService.build_location_breadcrumbs(session)
        ql = clean_q.lower()
        for loc in all_locs:
            hay = f"{loc.name} {loc.code or ''} {loc.description or ''} {loc_crumbs.get(loc.id or 0, '')}".lower()
            if ql in hay:
                matched_locations.append(loc)
                if len(matched_locations) >= 6:
                    break
        matched_items = (await InventoryService.search_items(session, query=clean_q))[:8]

    ctx = await _base_context(
        request,
        session,
        current_user,
        q=clean_q,
        matched_locations=matched_locations,
        matched_items=matched_items,
        loc_crumbs=loc_crumbs,
    )
    return templates.TemplateResponse(request, "partials/omni_search_results.html", ctx)


@router.get("/", response_class=HTMLResponse)
async def kiosk_dashboard(
    request: Request,
    q: str = Query(default=""),
    category_id: str = Query(default=""),
    location_id: str = Query(default=""),
    batch_created: int | None = Query(default=None),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> Response:
    cat_int = int(category_id) if category_id.strip().isdigit() else None
    loc_int = int(location_id) if location_id.strip().isdigit() else None

    # Allow scanning BKR:LOC:<id> or BKR:ITEM:<id> directly into the search bar
    if q.strip().upper().startswith("BKR:"):
        parsed = QrService.parse_code(q)
        if parsed.kind == "location" and parsed.entity_id is not None:
            return RedirectResponse(url=f"/locations/{parsed.entity_id}", status_code=303)
        if parsed.kind == "item" and parsed.entity_id is not None:
            return RedirectResponse(url=f"/items/{parsed.entity_id}", status_code=303)

    items = await InventoryService.search_items(
        session,
        query=q,
        category_id=cat_int,
        location_id=loc_int,
    )
    if not q.strip() and cat_int is None and loc_int is None:
        dashboard_items = sorted(
            items,
            key=lambda s: (not s.is_low_stock, -(s.item.id or 0)),
        )[:12]
    else:
        dashboard_items = items

    locations = await InventoryService.list_locations(session)
    loc_crumbs = await InventoryService.build_location_breadcrumbs(session)
    cat_paths = await InventoryService.build_category_paths(session)

    ctx = await _base_context(
        request,
        session,
        current_user,
        active_nav="dashboard",
        items=dashboard_items,
        all_filtered_count=len(items),
        locations=locations,
        loc_crumbs=loc_crumbs,
        cat_paths=cat_paths,
        q=q,
        selected_category_id=cat_int,
        selected_location_id=loc_int,
        batch_created=batch_created,
        total_items_count=len(items),
        total_locations_count=len(locations),
    )

    if request.headers.get("HX-Request") == "true" and request.headers.get("HX-Target") == "inventory-results":
        return templates.TemplateResponse(request, "partials/dashboard_items_table.html", ctx)
    return templates.TemplateResponse(request, "dashboard.html", ctx)


@router.get("/inventory", response_class=HTMLResponse)
async def inventory_master_view(
    request: Request,
    q: str = Query(default=""),
    domain: str = Query(default="all"),
    category_id: str = Query(default=""),
    location_id: str = Query(default=""),
    low_only: str = Query(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> Response:
    if q.strip().upper().startswith("BKR:"):
        parsed = QrService.parse_code(q)
        if parsed.kind == "location" and parsed.entity_id is not None:
            return RedirectResponse(url=f"/locations/{parsed.entity_id}", status_code=303)
        if parsed.kind == "item" and parsed.entity_id is not None:
            return RedirectResponse(url=f"/items/{parsed.entity_id}", status_code=303)

    cat_int = int(category_id) if category_id.strip().isdigit() else None
    loc_int = int(location_id) if location_id.strip().isdigit() else None
    only_low = low_only.strip().lower() in ("1", "true", "on", "yes")
    clean_domain = (domain or "all").strip().lower()

    items = await InventoryService.search_items(
        session,
        query=q,
        category_id=cat_int,
        location_id=loc_int,
    )
    if clean_domain not in ("", "all"):
        items = [s for s in items if (s.item.plugin_type or "electronics").lower() == clean_domain]
    if only_low:
        items = [s for s in items if s.is_low_stock]

    locations = await InventoryService.list_locations(session)
    loc_crumbs = await InventoryService.build_location_breadcrumbs(session)
    cat_paths = await InventoryService.build_category_paths(session)

    ctx = await _base_context(
        request,
        session,
        current_user,
        active_nav="inventory",
        selected_domain=clean_domain or "all",
        items=items,
        locations=locations,
        loc_crumbs=loc_crumbs,
        cat_paths=cat_paths,
        q=q,
        selected_category_id=cat_int,
        selected_location_id=loc_int,
        low_only=only_low,
    )
    if request.headers.get("HX-Request") == "true" and request.headers.get("HX-Target") == "inventory-table-stage":
        return templates.TemplateResponse(request, "partials/inventory_table.html", ctx)
    return templates.TemplateResponse(request, "inventory.html", ctx)


@router.get("/projects", response_class=HTMLResponse)
async def projects_teaser_view(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> HTMLResponse:
    ctx = await _base_context(
        request,
        session,
        current_user,
        active_nav="projects",
    )
    return templates.TemplateResponse(request, "projects_teaser.html", ctx)


@router.get("/locations", response_class=HTMLResponse)
async def locations_index(
    request: Request,
    selected: int | None = Query(default=None),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> HTMLResponse:
    md_data = await _build_location_master_detail_data(
        session,
        selected_id=selected,
        require_selected=False,
    )
    ctx = await _base_context(
        request,
        session,
        current_user,
        active_nav="locations",
        **md_data,
    )
    return templates.TemplateResponse(request, "locations.html", ctx)


@router.post("/locations/create")
async def create_location_form(
    name: str = Form(...),
    parent_id: str = Form(default=""),
    description: str = Form(default=""),
    photo: UploadFile | None = File(default=None),
    session: AsyncSession = Depends(get_session),
    _current_user: CurrentUserContext = Depends(require_permission("location:manage")),
) -> RedirectResponse:
    p_id = int(parent_id) if parent_id.strip().isdigit() else None
    img_path = await _save_upload(photo, prefix="loc")
    loc = await InventoryService.create_location(
        session,
        name=name,
        parent_id=p_id,
        description=description,
        image_path=img_path,
    )
    return RedirectResponse(url=f"/locations/{loc.id}", status_code=303)


@router.get("/locations/{location_id}", response_class=HTMLResponse)
async def location_dashboard(
    location_id: int,
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> HTMLResponse:
    md_data = await _build_location_master_detail_data(
        session,
        selected_id=location_id,
        require_selected=True,
    )
    ctx = await _base_context(
        request,
        session,
        current_user,
        active_nav="locations",
        **md_data,
    )
    if request.headers.get("HX-Request") == "true" and request.headers.get("HX-Target") == "location-detail-pane":
        return templates.TemplateResponse(request, "partials/location_detail_pane.html", ctx)
    return templates.TemplateResponse(request, "locations.html", ctx)


@router.post("/locations/{location_id}/photo")
async def update_location_photo(
    location_id: int,
    photo: UploadFile = File(...),
    session: AsyncSession = Depends(get_session),
    _current_user: CurrentUserContext = Depends(require_permission("location:manage")),
) -> RedirectResponse:
    loc = await InventoryService.get_location(session, location_id)
    if loc is None:
        raise HTTPException(status_code=404, detail="Storage location not found")
    img_path = await _save_upload(photo, prefix=f"loc{location_id}")
    if img_path:
        loc.image_path = img_path
        await session.commit()
    return RedirectResponse(url=f"/locations/{location_id}", status_code=303)


@router.get("/items/capture", response_class=HTMLResponse)
async def capture_item_view(
    request: Request,
    location_id: int | None = Query(default=None),
    prefill_value: str = Query(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> HTMLResponse:
    locations = await InventoryService.list_locations(session)
    loc_crumbs = await InventoryService.build_location_breadcrumbs(session)
    cat_paths = await InventoryService.build_category_paths(session)
    fp_service = get_footprint_service()

    ctx = await _base_context(
        request,
        session,
        current_user,
        active_nav="capture",
        locations=locations,
        loc_crumbs=loc_crumbs,
        cat_paths=cat_paths,
        preselected_location_id=location_id,
        prefill_value=prefill_value,
        footprint_total=fp_service.total_count,
        footprint_images=fp_service.image_count,
    )
    return templates.TemplateResponse(request, "capture.html", ctx)


@router.post("/items/capture/analyze", response_class=HTMLResponse)
async def analyze_capture_htmx(
    request: Request,
    prompt_text: str = Form(default=""),
    storage_location_id: str = Form(default=""),
    camera_image: UploadFile | None = File(default=None),
    upload_image: UploadFile | None = File(default=None),
    webcam_image_base64: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("item:create")),
) -> HTMLResponse:
    kiosk_cfg = await SettingsService.get_effective_kiosk_config(session)
    i18n = get_i18n_service()
    locale = i18n.resolve_locale(
        request=request,
        user=current_user.user,
        default_locale_override=kiosk_cfg.kiosk_default_locale,
    )
    t_fn = i18n.make_translator(locale)
    target_lang = "de" if locale == "de" else "en"
    loc_int = int(storage_location_id) if storage_location_id.strip().isdigit() else None

    locations = await InventoryService.list_locations(session)
    loc_crumbs = await InventoryService.build_location_breadcrumbs(session)
    cat_paths = await InventoryService.build_category_paths(session)

    raw_bytes: bytes | None = None
    capture_error: str | None = None

    if camera_image is not None and camera_image.filename:
        data = await camera_image.read()
        if data:
            raw_bytes = data
    elif upload_image is not None and upload_image.filename:
        data = await upload_image.read()
        if data:
            raw_bytes = data
    elif webcam_image_base64.strip():
        try:
            raw_bytes = ImageService.decode_data_url(webcam_image_base64)
        except Exception:
            capture_error = t_fn("capture.error_invalid_image")

    if not raw_bytes and not prompt_text.strip() and not capture_error:
        capture_error = t_fn("capture.error_empty_input")

    staged_image_url: str | None = None
    processed_img: ProcessedCaptureImage | None = None
    if raw_bytes and not capture_error:
        try:
            processed_img = ImageService.normalize_and_compress(raw_bytes)
            staged_image_url = ImageService.save_staged_capture(processed_img)
        except Exception:
            capture_error = t_fn("capture.error_invalid_image")

    outcome = None
    draft = None
    draft_items: list[Any] = []
    detections: list[Any] = []
    fp_resolved = None
    fp_map: dict[int, dict[str, Any] | None] = {}

    if not capture_error or prompt_text.strip():
        outcome = await LLMService.capture_multimodal(
            session=session,
            prompt_text=prompt_text,
            image_bytes=processed_img.jpeg_bytes if processed_img else None,
            mime_type="image/jpeg",
            target_language=target_lang,  # type: ignore[arg-type]
        )
        draft = outcome.result
        draft_items = outcome.items
        detections = outcome.detections
        fp_srv = get_footprint_service()
        fp_resolved = fp_srv.resolve_one(
            draft.attributes.get("footprint") or draft.attributes.get("package")
        )
        for idx, ditem in enumerate(draft_items):
            fp_map[idx] = fp_srv.resolve_one(
                ditem.attributes.get("footprint") or ditem.attributes.get("package")
            )

    ctx = await _base_context(
        request,
        session,
        current_user,
        active_nav="capture",
        prompt_text=prompt_text,
        outcome=outcome,
        draft=draft,
        draft_items=draft_items,
        detections=detections,
        fp_resolved=fp_resolved,
        fp_map=fp_map,
        staged_image_url=staged_image_url,
        image_meta=processed_img,
        capture_error=capture_error,
        locations=locations,
        loc_crumbs=loc_crumbs,
        cat_paths=cat_paths,
        preselected_location_id=loc_int,
        prefill_value="",
    )
    if request.headers.get("HX-Request") == "true":
        return templates.TemplateResponse(request, "partials/capture_review.html", ctx)
    return templates.TemplateResponse(request, "capture.html", ctx)


@router.post("/items/create")
async def create_item_form(
    background_tasks: BackgroundTasks,
    name: str = Form(...),
    description: str = Form(default=""),
    category_id: str = Form(default=""),
    category_path_str: str = Form(default=""),
    approve_new_category: str = Form(default="true"),
    unit: str = Form(default="pcs"),
    min_quantity: float = Form(default=0.0),
    storage_location_id: str = Form(default=""),
    initial_quantity: float = Form(default=1.0),
    attr_value: str = Form(default=""),
    attr_footprint: str = Form(default=""),
    attr_package: str = Form(default=""),
    attr_mpn: str = Form(default=""),
    attr_manufacturer: str = Form(default=""),
    attr_voltage: str = Form(default=""),
    attr_datasheet_url: str = Form(default=""),
    staged_image_url: str = Form(default=""),
    ocr_text: str = Form(default=""),
    bbox_json: str = Form(default=""),
    contribute_to_partlens: str = Form(default=""),
    photo: UploadFile | None = File(default=None),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("item:create")),
) -> RedirectResponse:
    cat_int = int(category_id) if category_id.strip().isdigit() else None
    loc_int = int(storage_location_id) if storage_location_id.strip().isdigit() else None
    cat_parts = [
        p.strip()
        for p in category_path_str.replace("›", ">").replace("/", ">").split(">")
        if p.strip()
    ]
    can_approve = (
        approve_new_category.lower() in ("true", "1", "on", "yes")
        and current_user.has_permission("ai:approve_category")
    )

    override_bytes: bytes | None = None
    if photo is not None and photo.filename:
        raw_override = await photo.read()
        if raw_override:
            override_bytes = raw_override

    try:
        img_path = ImageService.finalize_item_image(
            staged_url=staged_image_url.strip() or None,
            new_upload_bytes=override_bytes,
        )
    except Exception:
        img_path = ImageService.finalize_item_image(staged_url=staged_image_url.strip() or None)

    attrs = {
        "value": attr_value.strip(),
        "footprint": attr_footprint.strip(),
        "package": attr_package.strip(),
        "mpn": attr_mpn.strip(),
        "manufacturer": attr_manufacturer.strip(),
        "voltage": attr_voltage.strip(),
        "datasheet_url": attr_datasheet_url.strip(),
    }

    item = await InventoryService.create_item(
        session,
        name=name,
        user_id=current_user.id,
        plugin_type="electronics",
        description=description,
        category_id=cat_int,
        category_path=cat_parts or None,
        allow_create_category=can_approve,
        unit=unit,
        min_quantity=min_quantity,
        storage_location_id=loc_int,
        initial_quantity=initial_quantity,
        attributes=attrs,
        image_path=img_path,
    )

    settings = get_settings()
    should_contribute = contribute_to_partlens.lower() in ("true", "1", "on", "yes")
    if (
        settings.partlens_enabled
        and current_user.has_permission("dataset:contribute")
        and should_contribute
        and item.image_path
        and item.id is not None
    ):
        summary = await InventoryService.get_item_summary(session, item.id)
        resolved_cats = (
            [p.strip() for p in summary.category_path.split("›") if p.strip()]
            if summary and summary.category_path
            else (cat_parts or ["Electronics"])
        )
        parsed_bbox: list[float] | None = None
        if bbox_json.strip():
            try:
                raw_b = json.loads(bbox_json)
                if isinstance(raw_b, list) and len(raw_b) == 4:
                    parsed_bbox = [float(x) for x in raw_b]
            except Exception:
                parsed_bbox = None
        payload = PartLensSyncService.build_ingest_payload(
            plugin_type=item.plugin_type,
            verified_by_user=current_user.username,
            item_name=item.name,
            category_path=resolved_cats,
            ocr_text=ocr_text.strip() or None,
            attributes=item.attributes or {},
            bbox=parsed_bbox,
        )
        background_tasks.add_task(
            PartLensSyncService.export_verified_sample,
            item_id=item.id,
            image_url=item.image_path,
            payload=payload,
        )

    return RedirectResponse(url=f"/items/{item.id}", status_code=303)


@router.post("/items/create-batch")
async def create_items_batch_form(
    request: Request,
    background_tasks: BackgroundTasks,
    photo: UploadFile | None = File(default=None),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("item:create")),
) -> RedirectResponse:
    form = await request.form()
    staged_image_url = str(form.get("staged_image_url") or "").strip()
    contribute_raw = str(form.get("contribute_to_partlens") or "").strip()
    should_contribute = contribute_raw.lower() in ("true", "1", "on", "yes")

    try:
        item_count = max(0, min(50, int(str(form.get("item_count") or "0"))))
    except ValueError:
        item_count = 0

    override_bytes: bytes | None = None
    if photo is not None and photo.filename:
        raw_override = await photo.read()
        if raw_override:
            override_bytes = raw_override

    try:
        shared_img_path = ImageService.finalize_item_image(
            staged_url=staged_image_url or None,
            new_upload_bytes=override_bytes,
        )
    except Exception:
        shared_img_path = ImageService.finalize_item_image(staged_url=staged_image_url or None)

    settings = get_settings()
    created_ids: list[int] = []

    for idx in range(item_count):
        inc = str(form.get(f"include__{idx}") or "").lower()
        if inc not in ("true", "1", "on", "yes"):
            continue
        name = str(form.get(f"name__{idx}") or "").strip()
        if not name:
            continue

        description = str(form.get(f"description__{idx}") or "").strip()
        cat_str = str(form.get(f"category_path_str__{idx}") or "")
        cat_parts = [
            p.strip()
            for p in cat_str.replace("›", ">").replace("/", ">").split(">")
            if p.strip()
        ]
        approve_raw = str(form.get(f"approve_new_category__{idx}") or "true")
        can_approve = (
            approve_raw.lower() in ("true", "1", "on", "yes")
            and current_user.has_permission("ai:approve_category")
        )

        loc_str = str(form.get(f"storage_location_id__{idx}") or "").strip()
        loc_int = int(loc_str) if loc_str.isdigit() else None

        try:
            init_qty = max(0.0, float(str(form.get(f"initial_quantity__{idx}") or "1")))
        except ValueError:
            init_qty = 1.0
        try:
            min_qty = max(0.0, float(str(form.get(f"min_quantity__{idx}") or "0")))
        except ValueError:
            min_qty = 0.0

        unit = str(form.get(f"unit__{idx}") or "pcs").strip() or "pcs"
        attrs = {
            "value": str(form.get(f"attr_value__{idx}") or "").strip(),
            "footprint": str(form.get(f"attr_footprint__{idx}") or "").strip(),
            "package": str(form.get(f"attr_package__{idx}") or "").strip(),
            "mpn": str(form.get(f"attr_mpn__{idx}") or "").strip(),
            "manufacturer": str(form.get(f"attr_manufacturer__{idx}") or "").strip(),
            "voltage": str(form.get(f"attr_voltage__{idx}") or "").strip(),
            "datasheet_url": str(form.get(f"attr_datasheet_url__{idx}") or "").strip(),
        }
        ocr_val = str(form.get(f"ocr_text__{idx}") or "").strip()
        bbox_raw_str = str(form.get(f"bbox_json__{idx}") or "").strip()

        item = await InventoryService.create_item(
            session,
            name=name,
            user_id=current_user.id,
            plugin_type="electronics",
            description=description,
            category_path=cat_parts or None,
            allow_create_category=can_approve,
            unit=unit,
            min_quantity=min_qty,
            storage_location_id=loc_int,
            initial_quantity=init_qty,
            attributes=attrs,
            image_path=shared_img_path,
        )
        if item.id is not None:
            created_ids.append(item.id)

        if (
            settings.partlens_enabled
            and current_user.has_permission("dataset:contribute")
            and should_contribute
            and item.image_path
            and item.id is not None
        ):
            parsed_bbox: list[float] | None = None
            if bbox_raw_str:
                try:
                    b_arr = json.loads(bbox_raw_str)
                    if isinstance(b_arr, list) and len(b_arr) == 4:
                        parsed_bbox = [float(x) for x in b_arr]
                except Exception:
                    parsed_bbox = None
            summary = await InventoryService.get_item_summary(session, item.id)
            resolved_cats = (
                [p.strip() for p in summary.category_path.split("›") if p.strip()]
                if summary and summary.category_path
                else (cat_parts or ["Electronics"])
            )
            payload = PartLensSyncService.build_ingest_payload(
                plugin_type=item.plugin_type,
                verified_by_user=current_user.username,
                item_name=item.name,
                category_path=resolved_cats,
                ocr_text=ocr_val or None,
                attributes=item.attributes or {},
                bbox=parsed_bbox,
            )
            background_tasks.add_task(
                PartLensSyncService.export_verified_sample,
                item_id=item.id,
                image_url=item.image_path,
                payload=payload,
            )

    if len(created_ids) == 1:
        return RedirectResponse(url=f"/items/{created_ids[0]}", status_code=303)
    if len(created_ids) > 1:
        return RedirectResponse(url=f"/?batch_created={len(created_ids)}", status_code=303)
    return RedirectResponse(url="/items/capture", status_code=303)


@router.get("/items/{item_id}/drawer", response_class=HTMLResponse)
async def item_detail_drawer_partial(
    item_id: int,
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> HTMLResponse:
    summary = await InventoryService.get_item_summary(session, item_id)
    if summary is None:
        raise HTTPException(status_code=404, detail="Item not found")

    fp_resolved = get_footprint_service().resolve_one(
        (summary.item.attributes or {}).get("footprint")
        or (summary.item.attributes or {}).get("package")
    )
    recent_tx = await InventoryService.list_recent_transactions(session, limit=6, item_id=item_id)
    ctx = await _base_context(
        request,
        session,
        current_user,
        active_nav="inventory",
        summary=summary,
        item=summary.item,
        fp_resolved=fp_resolved,
        recent_transactions=recent_tx,
    )
    return templates.TemplateResponse(request, "partials/item_detail_drawer.html", ctx)


@router.get("/items/{item_id}", response_class=HTMLResponse)
async def item_detail_view(
    item_id: int,
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> HTMLResponse:
    summary = await InventoryService.get_item_summary(session, item_id)
    if summary is None:
        raise HTTPException(status_code=404, detail="Item not found")

    locations = await InventoryService.list_locations(session)
    loc_crumbs = await InventoryService.build_location_breadcrumbs(session)
    fp_resolved = get_footprint_service().resolve_one(
        (summary.item.attributes or {}).get("footprint")
        or (summary.item.attributes or {}).get("package")
    )
    qr_svg = QrService.generate_svg(summary.item.code or f"BKR:ITEM:{item_id}", box_size=6, border=2)
    recent_tx = await InventoryService.list_recent_transactions(session, limit=10, item_id=item_id)

    ctx = await _base_context(
        request,
        session,
        current_user,
        active_nav="inventory",
        summary=summary,
        item=summary.item,
        locations=locations,
        loc_crumbs=loc_crumbs,
        fp_resolved=fp_resolved,
        qr_svg=qr_svg,
        recent_transactions=recent_tx,
    )
    return templates.TemplateResponse(request, "item_detail.html", ctx)


@router.post("/stocks/adjust", response_class=HTMLResponse)
async def adjust_stock_htmx(
    request: Request,
    item_id: int = Form(...),
    storage_location_id: int = Form(...),
    delta: float = Form(default=0.0),
    view_mode: str = Form(default="location_row"),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("stock:adjust")),
) -> Response:
    await InventoryService.adjust_stock(
        session,
        item_id=item_id,
        storage_location_id=storage_location_id,
        user_id=current_user.id,
        delta=delta,
        reason=TransactionReason.USAGE if delta < 0 else TransactionReason.INVENTORY,
    )

    if request.headers.get("HX-Request") != "true":
        referer = request.headers.get("referer") or f"/items/{item_id}"
        return RedirectResponse(url=referer, status_code=303)

    if view_mode in ("dashboard_card", "dashboard_row", "inventory_row", "item_drawer"):
        summary = await InventoryService.get_item_summary(session, item_id)
        if summary is None:
            return HTMLResponse("")
        if view_mode == "dashboard_row":
            ctx = await _base_context(request, session, current_user, s=summary)
            return templates.TemplateResponse(request, "partials/dashboard_item_row.html", ctx)
        if view_mode == "inventory_row":
            ctx = await _base_context(request, session, current_user, s=summary)
            return templates.TemplateResponse(request, "partials/inventory_item_row.html", ctx)
        if view_mode == "item_drawer":
            fp_resolved = get_footprint_service().resolve_one(
                (summary.item.attributes or {}).get("footprint")
                or (summary.item.attributes or {}).get("package")
            )
            recent_tx = await InventoryService.list_recent_transactions(session, limit=6, item_id=item_id)
            ctx = await _base_context(
                request,
                session,
                current_user,
                summary=summary,
                item=summary.item,
                fp_resolved=fp_resolved,
                recent_transactions=recent_tx,
            )
            return templates.TemplateResponse(request, "partials/item_detail_drawer.html", ctx)
        ctx = await _base_context(request, session, current_user, s=summary)
        return templates.TemplateResponse(request, "partials/item_card.html", ctx)

    rows = await InventoryService.get_location_stocks(session, storage_location_id)
    matched = next((r for r in rows if r.item.id == item_id), None)
    if matched is None:
        return HTMLResponse("")
    ctx = await _base_context(request, session, current_user, row=matched)
    return templates.TemplateResponse(request, "partials/location_stock_row.html", ctx)


@router.get("/labels/print", response_class=HTMLResponse)
async def print_label_view(
    request: Request,
    entity_type: str = Query(..., alias="type"),
    entity_id: int = Query(..., alias="id"),
    label_format: str = Query(default="", alias="format"),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> HTMLResponse:
    kiosk_cfg = await SettingsService.get_effective_kiosk_config(session)
    effective_format = (
        label_format.lower()
        if label_format.lower() in ("62x29mm", "a4")
        else kiosk_cfg.label_default_format
    )
    if entity_type == "location":
        loc = await InventoryService.get_location(session, entity_id)
        if loc is None:
            raise HTTPException(status_code=404, detail="Location not found")
        crumbs = await InventoryService.build_location_breadcrumbs(session)
        code = loc.code or f"BKR:LOC:{loc.id}"
        title = loc.name
        subtitle = crumbs.get(entity_id, loc.name)
        meta_line = loc.description or ""
        back_url = f"/locations/{entity_id}"
    elif entity_type == "item":
        summary = await InventoryService.get_item_summary(session, entity_id)
        if summary is None:
            raise HTTPException(status_code=404, detail="Item not found")
        code = summary.item.code or f"BKR:ITEM:{summary.item.id}"
        title = summary.item.name
        subtitle = summary.category_path
        attrs = summary.item.attributes or {}
        meta_parts = [str(attrs[k]) for k in ("value", "package", "mpn") if attrs.get(k)]
        meta_line = " · ".join(meta_parts)
        back_url = f"/items/{entity_id}"
    else:
        raise HTTPException(status_code=400, detail="Unsupported label type")

    qr_svg = QrService.generate_svg(code, box_size=7, border=1)
    ctx = await _base_context(
        request,
        session,
        current_user,
        active_nav="locations",
        entity_type=entity_type,
        entity_id=entity_id,
        label_format=effective_format,
        label_code=code,
        label_title=title,
        label_subtitle=subtitle,
        label_meta=meta_line,
        qr_svg=qr_svg,
        back_url=back_url,
    )
    return templates.TemplateResponse(request, "label_print.html", ctx)


@router.get("/restock", response_class=HTMLResponse)
async def restock_view(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> HTMLResponse:
    entries = await RestockService.list_restock_items(session)
    locations = await InventoryService.list_locations(session)
    loc_crumbs = await InventoryService.build_location_breadcrumbs(session)
    ctx = await _base_context(
        request,
        session,
        current_user,
        active_nav="restock",
        entries=entries,
        locations=locations,
        loc_crumbs=loc_crumbs,
    )
    return templates.TemplateResponse(request, "restock.html", ctx)


@router.post("/restock/{item_id}/status")
async def update_restock_status_form(
    item_id: int,
    restock_status: str = Form(...),
    restock_note: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    _current_user: CurrentUserContext = Depends(require_permission("restock:manage")),
) -> RedirectResponse:
    status_enum = RestockStatus(restock_status)
    await RestockService.update_status(
        session,
        item_id=item_id,
        restock_status=status_enum,
        restock_note=restock_note,
    )
    return RedirectResponse(url="/restock", status_code=303)


@router.post("/restock/{item_id}/receive")
async def receive_restock_form(
    item_id: int,
    quantity: float = Form(...),
    storage_location_id: str = Form(default=""),
    note: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("restock:manage")),
) -> RedirectResponse:
    loc_int = int(storage_location_id) if storage_location_id.strip().isdigit() else None
    await RestockService.receive_stock(
        session,
        item_id=item_id,
        quantity=quantity,
        user_id=current_user.id,
        storage_location_id=loc_int,
        note=note,
    )
    return RedirectResponse(url="/restock", status_code=303)


async def _admin_context(
    request: Request,
    session: AsyncSession,
    current_user: CurrentUserContext,
    *,
    tab: str = "",
    saved: str = "",
    error: str = "",
    merged: int | None = None,
    imported: int | None = None,
    skipped: int | None = None,
    backup_created: str = "",
) -> dict[str, Any]:
    is_sys_admin = current_user.has_permission("system:admin")
    can_manage_cats = current_user.has_any_permission(
        "location:manage",
        "ai:approve_category",
        "system:admin",
    )

    allowed_tabs: list[str] = []
    if is_sys_admin:
        allowed_tabs.extend(["llm", "kiosk"])
    if can_manage_cats:
        allowed_tabs.append("categories")
    if is_sys_admin:
        allowed_tabs.append("backup")

    active_tab = tab if tab in allowed_tabs else allowed_tabs[0]

    llm_cfg = await SettingsService.get_effective_llm_config(session)
    llm_profiles = await SettingsService.get_all_llm_profiles_public(session)
    llm_initial_models = LLMService.get_initial_model_options(llm_cfg.provider, llm_cfg.model)
    kiosk_cfg = await SettingsService.get_effective_kiosk_config(session)
    readonly_env = SettingsService.get_readonly_env_info()
    category_stats = await InventoryService.list_categories_with_stats(session)
    backups = BackupService.list_backups() if is_sys_admin else []
    locations = await InventoryService.list_locations(session)
    loc_crumbs = await InventoryService.build_location_breadcrumbs(session)

    return await _base_context(
        request,
        session,
        current_user,
        active_nav="admin",
        allowed_tabs=allowed_tabs,
        active_tab=active_tab,
        is_sys_admin=is_sys_admin,
        can_manage_cats=can_manage_cats,
        llm_cfg=llm_cfg,
        llm_profiles=llm_profiles,
        llm_initial_models=llm_initial_models,
        kiosk_cfg=kiosk_cfg,
        readonly_env=readonly_env,
        category_stats=category_stats,
        backups=backups,
        locations=locations,
        loc_crumbs=loc_crumbs,
        saved=saved,
        error_msg=error,
        merged_count=merged,
        imported_count=imported,
        skipped_count=skipped,
        backup_created=backup_created,
    )


@router.get("/admin", response_class=HTMLResponse)
async def admin_dialog_view(
    request: Request,
    tab: str = Query(default=""),
    saved: str = Query(default=""),
    error: str = Query(default=""),
    merged: int | None = Query(default=None),
    imported: int | None = Query(default=None),
    skipped: int | None = Query(default=None),
    backup_created: str = Query(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(
        require_any_permission("system:admin", "location:manage", "ai:approve_category")
    ),
) -> HTMLResponse:
    ctx = await _admin_context(
        request,
        session,
        current_user,
        tab=tab,
        saved=saved,
        error=error,
        merged=merged,
        imported=imported,
        skipped=skipped,
        backup_created=backup_created,
    )
    return templates.TemplateResponse(request, "admin.html", ctx)


@router.get("/admin/data")
async def legacy_data_portability_redirect(
    imported: int | None = Query(default=None),
    skipped: int | None = Query(default=None),
    backup_created: str = Query(default=""),
    _current_user: CurrentUserContext = Depends(get_current_user),
) -> RedirectResponse:
    params = ["tab=backup"]
    if imported is not None:
        params.append(f"imported={imported}")
    if skipped is not None:
        params.append(f"skipped={skipped}")
    if backup_created:
        params.append(f"backup_created={backup_created}")
    return RedirectResponse(url=f"/admin?{'&'.join(params)}", status_code=303)


@router.post("/admin/settings/llm")
async def save_llm_settings_form(
    request: Request,
    provider: str = Form(...),
    base_url: str = Form(default="http://localhost:1234/v1"),
    model: str = Form(...),
    api_key: str = Form(default=""),
    clear_api_key: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> Response:
    prov = provider if provider in ("openai_compatible", "gemini", "anthropic") else "openai_compatible"
    await SettingsService.save_llm_provider_settings(
        session,
        provider=prov,
        base_url=base_url,
        model=model,
        api_key=api_key,
        clear_api_key=clear_api_key.lower() in ("true", "1", "on", "yes"),
        user_id=current_user.id,
    )

    if request.headers.get("HX-Request") == "true":
        ctx = await _admin_context(request, session, current_user, tab="llm", saved="llm")
        return templates.TemplateResponse(request, "partials/admin_tab_llm.html", ctx)
    return RedirectResponse(url="/admin?tab=llm&saved=llm", status_code=303)


@router.post("/admin/llm/test", response_class=HTMLResponse)
async def test_llm_connection_htmx(
    request: Request,
    provider: str = Form(default=""),
    base_url: str = Form(default=""),
    model: str = Form(default=""),
    api_key: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> HTMLResponse:
    prov = (
        provider  # type: ignore[assignment]
        if provider in ("openai_compatible", "gemini", "anthropic")
        else None
    )
    outcome = await LLMService.test_connection(
        session,
        provider=prov,  # type: ignore[arg-type]
        base_url=base_url or None,
        model=model or None,
        api_key=api_key or None,
    )
    ctx = await _base_context(request, session, current_user, active_nav="admin", test_outcome=outcome)
    return templates.TemplateResponse(request, "partials/llm_test_result.html", ctx)


@router.post("/admin/settings/kiosk")
async def save_kiosk_settings_form(
    request: Request,
    label_default_format: str = Form(default="62x29mm"),
    kiosk_default_theme: str = Form(default="dark"),
    kiosk_default_locale: str = Form(default="en"),
    kiosk_auto_logout_seconds: int = Form(default=60),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> Response:
    await SettingsService.update_many(
        session,
        {
            "label.default_format": "a4" if label_default_format.lower() == "a4" else "62x29mm",
            "kiosk.default_theme": "light" if kiosk_default_theme.lower() == "light" else "dark",
            "kiosk.default_locale": "de" if kiosk_default_locale.lower() == "de" else "en",
            "kiosk.auto_logout_seconds": max(10, int(kiosk_auto_logout_seconds)),
        },
        user_id=current_user.id,
    )
    if request.headers.get("HX-Request") == "true":
        ctx = await _admin_context(request, session, current_user, tab="kiosk", saved="kiosk")
        return templates.TemplateResponse(request, "partials/admin_tab_kiosk.html", ctx)
    return RedirectResponse(url="/admin?tab=kiosk&saved=kiosk", status_code=303)


@router.post("/admin/categories/create")
async def create_category_admin_form(
    request: Request,
    category_path_str: str = Form(...),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(
        require_any_permission("location:manage", "ai:approve_category", "system:admin")
    ),
) -> Response:
    parts = [
        p.strip()
        for p in category_path_str.replace("›", ">").replace("/", ">").split(">")
        if p.strip()
    ]
    if parts:
        await InventoryService.ensure_category_path(session, parts, plugin_type="electronics")
        await session.commit()
    if request.headers.get("HX-Request") == "true":
        ctx = await _admin_context(
            request,
            session,
            current_user,
            tab="categories",
            saved="category_created",
        )
        return templates.TemplateResponse(request, "partials/admin_tab_categories.html", ctx)
    return RedirectResponse(url="/admin?tab=categories&saved=category_created", status_code=303)


@router.post("/admin/categories/{category_id}/rename")
async def rename_category_admin_form(
    request: Request,
    category_id: int,
    name: str = Form(...),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(
        require_any_permission("location:manage", "ai:approve_category", "system:admin")
    ),
) -> Response:
    try:
        await InventoryService.rename_category(session, category_id=category_id, new_name=name)
    except ValueError as exc:
        if request.headers.get("HX-Request") == "true":
            ctx = await _admin_context(
                request,
                session,
                current_user,
                tab="categories",
                error=str(exc),
            )
            return templates.TemplateResponse(request, "partials/admin_tab_categories.html", ctx)
        from urllib.parse import quote

        return RedirectResponse(
            url=f"/admin?tab=categories&error={quote(str(exc))}",
            status_code=303,
        )
    if request.headers.get("HX-Request") == "true":
        ctx = await _admin_context(
            request,
            session,
            current_user,
            tab="categories",
            saved="category_renamed",
        )
        return templates.TemplateResponse(request, "partials/admin_tab_categories.html", ctx)
    return RedirectResponse(url="/admin?tab=categories&saved=category_renamed", status_code=303)


@router.post("/admin/categories/merge")
async def merge_categories_admin_form(
    request: Request,
    source_category_id: int = Form(...),
    target_category_id: int = Form(...),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(
        require_any_permission("location:manage", "ai:approve_category", "system:admin")
    ),
) -> Response:
    try:
        stats = await InventoryService.merge_categories(
            session,
            source_category_id=source_category_id,
            target_category_id=target_category_id,
        )
    except ValueError as exc:
        if request.headers.get("HX-Request") == "true":
            ctx = await _admin_context(
                request,
                session,
                current_user,
                tab="categories",
                error=str(exc),
            )
            return templates.TemplateResponse(request, "partials/admin_tab_categories.html", ctx)
        from urllib.parse import quote

        return RedirectResponse(
            url=f"/admin?tab=categories&error={quote(str(exc))}",
            status_code=303,
        )
    if request.headers.get("HX-Request") == "true":
        ctx = await _admin_context(
            request,
            session,
            current_user,
            tab="categories",
            merged=stats["moved_items"],
        )
        return templates.TemplateResponse(request, "partials/admin_tab_categories.html", ctx)
    return RedirectResponse(
        url=f"/admin?tab=categories&merged={stats['moved_items']}",
        status_code=303,
    )


@router.post("/admin/backups/create")
async def create_backup_form(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> Response:
    archive = BackupService.create_backup_archive()
    if request.headers.get("HX-Request") == "true":
        ctx = await _admin_context(
            request,
            session,
            current_user,
            tab="backup",
            backup_created=archive.name,
        )
        return templates.TemplateResponse(request, "partials/admin_tab_backup.html", ctx)
    return RedirectResponse(url=f"/admin?tab=backup&backup_created={archive.name}", status_code=303)


@router.post("/admin/import/preview", response_class=HTMLResponse)
async def preview_csv_htmx(
    request: Request,
    csv_file: UploadFile = File(...),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> HTMLResponse:
    raw = await csv_file.read()
    staged = BackupService.stage_csv_preview(raw, filename=csv_file.filename or "import.csv")
    locations = await InventoryService.list_locations(session)
    loc_crumbs = await InventoryService.build_location_breadcrumbs(session)
    ctx = await _base_context(
        request,
        session,
        current_user,
        active_nav="admin",
        staged=staged,
        importable_fields=IMPORTABLE_FIELDS,
        locations=locations,
        loc_crumbs=loc_crumbs,
    )
    return templates.TemplateResponse(request, "partials/csv_preview.html", ctx)


@router.post("/admin/import/confirm")
async def confirm_csv_form(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> Response:
    form = await request.form()
    token = str(form.get("token") or "")
    default_loc_raw = str(form.get("default_location_id") or "")
    default_loc = int(default_loc_raw) if default_loc_raw.isdigit() else None

    mapping: dict[str, str] = {}
    for key, val in form.items():
        if key.startswith("map__"):
            col_header = key.removeprefix("map__")
            mapping[col_header] = str(val)

    try:
        stats = await BackupService.execute_staged_csv_import(
            session,
            token=token,
            mapping=mapping,
            user_id=current_user.id,
            default_location_id=default_loc,
        )
    except ValueError as exc:
        if request.headers.get("HX-Request") == "true":
            ctx = await _admin_context(
                request,
                session,
                current_user,
                tab="backup",
                error=str(exc),
            )
            return templates.TemplateResponse(request, "partials/admin_tab_backup.html", ctx)
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if request.headers.get("HX-Request") == "true":
        ctx = await _admin_context(
            request,
            session,
            current_user,
            tab="backup",
            imported=stats["imported"],
            skipped=stats["skipped"],
        )
        return templates.TemplateResponse(request, "partials/admin_tab_backup.html", ctx)

    return RedirectResponse(
        url=f"/admin?tab=backup&imported={stats['imported']}&skipped={stats['skipped']}",
        status_code=303,
    )
