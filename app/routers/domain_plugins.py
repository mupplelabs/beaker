"""Phase 3B domain plugin routes: Filament (#28) and Literature (#30)."""

from __future__ import annotations

from functools import lru_cache
from typing import Any

import re

from fastapi import APIRouter, Body, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_session
from app.models import Item, ItemPreviewMode, ItemStock, StockTransaction, StorageLocation, TransactionReason, utcnow
from app.routers.views import _render_inventory_row_response, _render_item_drawer_response
from app.services import (
    CurrentUserContext,
    enforce_plugin_write_access,
    get_current_user,
    require_any_permission,
    require_permission,
)
from app.services.filament_service import FilamentService
from app.services.item_event_service import ItemEventError, ItemEventService
from app.services.lending_service import LendingError, LendingService
from app.services.rating_service import RatingError, RatingService
from app.services.literature_service import (
    LiteratureLendingService,
    LiteratureLookupService,
)
from app.services.plugin_service import get_plugin_loader_service
from app.services import InventoryService
from app.services.image_service import ImageService
from app.services.settings_service import SettingsService
from plugins.filament.hooks import (
    FilamentLookupChain,
    LocalCacheProvider,
    OpenFilamentDbCatalogService,
)
from plugins.filament.ofd_sqlite import FilamentLookupService
from plugins.filament.schema import (
    DEFAULT_DIAMETER_MM,
    MATERIALS,
    QUICK_CONSUME_GRAMS,
    compute_net_weight,
    extract_filament_attributes_from_text,
    normalize_hex,
    normalize_material,
    parse_rfid_payload,
)

router = APIRouter(tags=["domain-plugins"])


@lru_cache
def get_literature_lookup_service() -> LiteratureLookupService:
    return LiteratureLookupService()


async def _item_for(session: AsyncSession, current_user: CurrentUserContext, item_id: int, domain: str) -> Item:
    item = await session.get(Item, item_id)
    if item is None or item.plugin_type != domain:
        raise HTTPException(status_code=404, detail="Item not found")
    await enforce_plugin_write_access(session, current_user, domain)
    return item


async def _respond(
    request: Request, session: AsyncSession, current_user: CurrentUserContext, item_id: int
) -> Response:
    if request.headers.get("HX-Request") == "true":
        resp = await _render_item_drawer_response(request, session, current_user, item_id)
        resp.headers["HX-Trigger"] = "beakerItemUpdated"
        return resp
    from urllib.parse import urlsplit

    ref_path = urlsplit(request.headers.get("referer") or "")
    target = f"{ref_path.path}?{ref_path.query}" if ref_path.path.startswith("/") and ref_path.query else ref_path.path
    return RedirectResponse(url=target if target.startswith("/") else f"/items/{item_id}", status_code=303)


# ------------------------------------------------------------------ Filament (#28)
@router.post("/items/{item_id}/filament/consume")
async def filament_consume(
    item_id: int,
    request: Request,
    grams: float = Form(...),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("stock:adjust")),
) -> Response:
    await _item_for(session, current_user, item_id, "filament")
    if grams <= 0 or grams > 10000:
        raise HTTPException(status_code=422, detail="grams must be between 0 and 10000")
    try:
        await FilamentService.consume(session, item_id=item_id, grams=grams, user_id=current_user.id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return await _respond(request, session, current_user, item_id)


@router.post("/api/plugins/filament/spools/{spool_id}/consume")
async def api_filament_spool_consume(
    spool_id: int,
    payload: dict[str, Any] = Body(...),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("stock:adjust")),
) -> JSONResponse:
    await _item_for(session, current_user, spool_id, "filament")
    raw_grams = payload.get("grams") if payload.get("grams") is not None else payload.get("used_g")
    try:
        grams = float(raw_grams)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail="grams must be a valid number") from exc
    if grams <= 0 or grams > 10000:
        raise HTTPException(status_code=422, detail="grams must be between 0 and 10000")
    note = str(payload.get("note") or "").strip() or None
    try:
        new_net = await FilamentService.consume(
            session,
            item_id=spool_id,
            grams=grams,
            user_id=current_user.id,
            note=note,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    item = await session.get(Item, spool_id)
    return JSONResponse(
        content={
            "ok": True,
            "item_id": spool_id,
            "consumed_g": round(grams, 1),
            "remaining_net_g": new_net,
            "restock_status": item.restock_status.value if item else "OK",
        }
    )


@router.post("/items/{item_id}/filament/weigh")
async def filament_weigh(
    item_id: int,
    request: Request,
    gross_g: float = Form(...),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("stock:adjust")),
) -> Response:
    await _item_for(session, current_user, item_id, "filament")
    try:
        await FilamentService.weigh(session, item_id=item_id, gross_g=gross_g, user_id=current_user.id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return await _respond(request, session, current_user, item_id)


@router.get("/api/v1/filament/ean/{ean}")
async def filament_ean_lookup(
    ean: str,
    hint: str = "",
    session: AsyncSession = Depends(get_session),
    _user: CurrentUserContext = Depends(require_permission("item:read")),
) -> JSONResponse:
    return JSONResponse(await FilamentLookupChain().lookup_ean(session, ean, hint_text=hint))


@router.get("/api/v1/filament/catalog/search")
async def filament_catalog_search(
    q: str = "",
    limit: int = 20,
    session: AsyncSession = Depends(get_session),
    _user: CurrentUserContext = Depends(require_permission("item:read")),
) -> JSONResponse:
    items = await LocalCacheProvider().search(session, q, limit=limit)
    return JSONResponse({"items": items, "count": len(items)})


@router.get("/api/plugins/filament/catalog/manufacturers")
async def filament_catalog_manufacturers(
    q: str = "",
    limit: int = 100,
    session: AsyncSession = Depends(get_session),
    _user: CurrentUserContext = Depends(require_permission("item:read")),
) -> JSONResponse:
    cfg = await SettingsService.get_effective_filament_config(session)
    if not cfg.openfilamentdb_enabled and not cfg.spoolman_community_enabled:
        return JSONResponse({"enabled": False, "manufacturers": [], "count": 0})
    ofd_svc = FilamentLookupService()
    if (cfg.openfilamentdb_enabled and ofd_svc.db_path.is_file()) or (
        cfg.spoolman_community_enabled and ofd_svc.community_service.db_path.is_file()
    ):
        manufacturers = ofd_svc.list_manufacturers(
            q=q,
            limit=limit,
            ofd_enabled=cfg.openfilamentdb_enabled,
            spoolman_community_enabled=cfg.spoolman_community_enabled,
        )
    elif cfg.openfilamentdb_enabled:
        manufacturers = OpenFilamentDbCatalogService().list_manufacturers(q=q, limit=limit)
    else:
        manufacturers = []
    return JSONResponse(
        {"enabled": True, "manufacturers": manufacturers, "count": len(manufacturers)}
    )


@router.get("/api/plugins/filament/catalog/search")
async def filament_catalog_search_v2(
    manufacturer: str = "",
    material: str = "",
    q: str = "",
    limit: int = 50,
    session: AsyncSession = Depends(get_session),
    _user: CurrentUserContext = Depends(require_permission("item:read")),
) -> JSONResponse:
    cfg = await SettingsService.get_effective_filament_config(session)
    if not cfg.openfilamentdb_enabled and not cfg.spoolman_community_enabled:
        return JSONResponse({"enabled": False, "items": [], "count": 0})
    ofd_svc = FilamentLookupService()
    if (cfg.openfilamentdb_enabled and ofd_svc.db_path.is_file()) or (
        cfg.spoolman_community_enabled and ofd_svc.community_service.db_path.is_file()
    ):
        items = ofd_svc.search(
            manufacturer=manufacturer,
            material=material,
            q=q,
            limit=limit,
            ofd_enabled=cfg.openfilamentdb_enabled,
            spoolman_community_enabled=cfg.spoolman_community_enabled,
        )
    elif cfg.openfilamentdb_enabled:
        items = OpenFilamentDbCatalogService().search(
            manufacturer=manufacturer, material=material, q=q, limit=limit
        )
    else:
        items = []
    return JSONResponse({"enabled": True, "items": items, "count": len(items)})


@router.post("/api/v1/filament/rfid/parse")
async def filament_rfid_parse(
    payload: Any = Body(..., embed=True),
    _user: CurrentUserContext = Depends(require_permission("item:read")),
) -> JSONResponse:
    return JSONResponse(parse_rfid_payload(payload))


@router.get("/api/v1/filament/parse-text")
async def filament_parse_text(
    text: str = "",
    _user: CurrentUserContext = Depends(require_permission("item:read")),
) -> JSONResponse:
    """Offline label-text fallback (no LLM): heuristic attribute extraction."""
    return JSONResponse({"attributes": extract_filament_attributes_from_text(text[:2000])})


def _f(raw: str) -> float | None:
    try:
        return float(raw.replace(",", ".")) if raw.strip() else None
    except ValueError:
        return None


def _created_response(request: Request, item_id: int) -> Response:
    url = f"/items/{item_id}?saved=1"
    if request.headers.get("HX-Request") == "true":
        return Response(status_code=204, headers={"HX-Redirect": url})
    return RedirectResponse(url=url, status_code=303)


async def _read_photo(photo: UploadFile | None) -> str | None:
    if photo is None or not photo.filename:
        return None
    blob = await photo.read()
    if not blob:
        return None
    try:
        return ImageService.finalize_item_image(new_upload_bytes=blob)
    except Exception:
        return None


_FILAMENT_SLUGS = {
    "PLA": "filament.pla",
    "PETG": "filament.petg",
    "ABS": "filament.abs_asa",
    "ASA": "filament.abs_asa",
    "TPU": "filament.tpu",
    "PA": "filament.engineering",
    "PC": "filament.engineering",
}


def _opt_bool(raw: str) -> bool | None:
    low = (raw or "").strip().lower()
    if low in ("1", "true", "on", "yes"):
        return True
    if low in ("0", "false", "off", "no"):
        return False
    return None


@router.post("/items/capture/filament")
async def capture_filament_spool(
    request: Request,
    name: str = Form(default=""),
    brand: str = Form(default=""),
    material: str = Form(default=""),
    color_name: str = Form(default=""),
    color_hex: str = Form(default=""),
    diameter_mm: str = Form(default=""),
    tare_weight_g: str = Form(default=""),
    gross_weight_g: str = Form(default=""),
    net_weight_g: str = Form(default=""),
    nominal_weight_g: str = Form(default=""),
    temp_nozzle: str = Form(default=""),
    temp_bed: str = Form(default=""),
    ean: str = Form(default=""),
    rfid_uid: str = Form(default=""),
    catalog_id: str = Form(default=""),
    finish: str = Form(default=""),
    pattern: str = Form(default=""),
    translucent: str = Form(default=""),
    glow: str = Form(default=""),
    storage_location_id: str = Form(default=""),
    default_storage_location_id: str = Form(default=""),
    ams_printer_id: str = Form(default=""),
    ams_slot_index: str = Form(default=""),
    ams_ams_id: str = Form(default="0"),
    ams_queue_id: str = Form(default=""),
    photo: UploadFile | None = File(default=None),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("item:create")),
) -> Response:
    """Direct spool capture without any LLM call (Issue #28)."""
    await enforce_plugin_write_access(session, current_user, "filament")
    mat = normalize_material(material)
    if material.strip() and mat is None:
        raise HTTPException(status_code=422, detail=f"material must be one of {', '.join(MATERIALS)}")
    tare, gross, net = _f(tare_weight_g), _f(gross_weight_g), _f(net_weight_g)
    if gross is not None and tare is not None:
        net = compute_net_weight(gross, tare)
    if net is None or net < 0:
        raise HTTPException(status_code=422, detail="Provide gross + tare weight or a net weight")
    clean_catalog_id = catalog_id.strip()
    if clean_catalog_id and not clean_catalog_id.startswith("ofd_"):
        clean_catalog_id = f"ofd_{clean_catalog_id}"
    attrs: dict[str, Any] = {
        "material": mat,
        "brand": brand.strip() or None,
        "color_name": color_name.strip() or None,
        "color_hex": normalize_hex(color_hex),
        "diameter_mm": _f(diameter_mm) or DEFAULT_DIAMETER_MM,
        "tare_weight_g": tare,
        "gross_weight_g": gross if gross is not None else (round(net + tare, 1) if tare is not None else None),
        "net_weight_g": net,
        "nominal_weight_g": _f(nominal_weight_g),
        "weight_confirmed": True,
        "temp_nozzle": temp_nozzle.strip() or None,
        "temp_bed": temp_bed.strip() or None,
        "ean": re.sub(r"\D", "", ean) or None,
        "rfid_uid": re.sub(r"[^0-9A-Fa-f]", "", rfid_uid).upper() or None,
        "catalog_id": clean_catalog_id or None,
        "default_storage_location_id": (
            int(default_storage_location_id.strip())
            if default_storage_location_id.strip().isdigit()
            else None
        ),
        "finish": finish.strip() or None,
        "pattern": pattern.strip() or None,
        "translucent": _opt_bool(translucent),
        "glow": _opt_bool(glow),
    }
    attrs = {k: v for k, v in attrs.items() if v is not None}
    auto_name = " ".join(
        p for p in (attrs.get("brand"), mat, attrs.get("color_name"), f"{attrs['diameter_mm']:g} mm") if p
    )
    loc_int = int(storage_location_id) if storage_location_id.strip().isdigit() else None
    item = await InventoryService.create_item(
        session,
        name=(name.strip() or auto_name or "Filament spool")[:200],
        user_id=current_user.id,
        plugin_type="filament",
        category_slug=_FILAMENT_SLUGS.get(mat or "", "filament"),
        allow_create_category=False,
        unit="g",
        storage_location_id=loc_int,
        initial_quantity=net,
        attributes=attrs,
        image_path=(img := await _read_photo(photo)),
        preview_mode=ItemPreviewMode.UPLOAD if img else ItemPreviewMode.FOOTPRINT,
    )
    q_id = int(ams_queue_id.strip()) if ams_queue_id.strip().isdigit() else None
    slot_idx = int(ams_slot_index.strip()) if ams_slot_index.strip().isdigit() else None
    ams_id_int = int(ams_ams_id.strip()) if ams_ams_id.strip().isdigit() else 0
    printer_id_clean = ams_printer_id.strip() or "default"
    if q_id is not None or (slot_idx is not None and 1 <= slot_idx <= 4):
        from sqlalchemy import select
        from app.models import AmsEventQueue
        from app.services.integrations.ams_sync_service import AmsSyncService

        if q_id is not None:
            try:
                await AmsSyncService.link_spool_to_event(
                    session,
                    event_id=q_id,
                    item_id=int(item.id),  # type: ignore[arg-type]
                    user_id=current_user.id,
                )
            except ValueError:
                pass
        elif slot_idx is not None and 1 <= slot_idx <= 4:
            await AmsSyncService.link_slot_to_item(
                session,
                printer_id=printer_id_clean,
                slot_index=slot_idx,
                item_id=int(item.id),  # type: ignore[arg-type]
                user_id=current_user.id,
                ams_id=ams_id_int,
            )
            pending_evts = (
                await session.execute(
                    select(AmsEventQueue).where(
                        AmsEventQueue.status == "pending",
                        AmsEventQueue.rfid_uid.is_(None),
                    )
                )
            ).scalars().all()
            for evt in pending_evts:
                evt_pid = evt.last_printer_id or evt.printer_id or "default"
                evt_slot = int(evt.last_slot_index or evt.slot_index or 0)
                if evt_slot == slot_idx and (evt_pid == printer_id_clean or printer_id_clean == "default"):
                    evt.status = "processed"
                    evt.matched_item_id = item.id
                    session.add(evt)
            await session.commit()
    return _created_response(request, item.id)


@router.get("/api/v1/filament/quick-grams")
async def filament_quick_grams(
    _user: CurrentUserContext = Depends(require_permission("item:read")),
) -> JSONResponse:
    return JSONResponse({"grams": list(QUICK_CONSUME_GRAMS)})


# ------------------------------------------------------------------ Literature (#30)
@router.get("/api/v1/literature/isbn/{isbn}")
async def literature_isbn_lookup(
    isbn: str,
    refresh: bool = False,
    session: AsyncSession = Depends(get_session),
    _user: CurrentUserContext = Depends(require_permission("item:create")),
) -> JSONResponse:
    svc = get_literature_lookup_service()
    from app.services.literature_service import normalize_isbn
    from app.services.settings_service import SettingsService

    if normalize_isbn(isbn) is None:
        raise HTTPException(status_code=422, detail="Invalid ISBN")
    lit_cfg = await SettingsService.get_effective_literature_config(session)
    meta = await svc.lookup(
        isbn,
        use_cache=not refresh,
        google_books_api_key=lit_cfg.google_books_api_key,
        preferred_provider=lit_cfg.preferred_provider,
        merge_fallback=lit_cfg.merge_fallback,
        web_fallback=lit_cfg.web_fallback,
        web_fallback_order=lit_cfg.web_fallback_order,
        session=session,
    )
    if meta is None:
        raise HTTPException(status_code=404, detail="ISBN not found")
    lit_categories = await InventoryService.list_categories(session, plugin_type="literature")
    suggested_cat = LiteratureLookupService.resolve_category(lit_categories, meta)
    cover_local = f"/uploads/{meta['cover_path']}" if meta.get("cover_path") else None
    return JSONResponse(
        {
            **meta,
            "cover_local_url": cover_local,
            "category_id": suggested_cat.id if suggested_cat is not None else None,
            "category_slug": suggested_cat.slug if suggested_cat is not None else "literature",
            "attributes": LiteratureLookupService.to_item_attributes(meta),
        },
        headers={"Cache-Control": "no-store"},
    )


_COVER_RE = re.compile(r"^covers/\d{13}\.jpg$")


@router.post("/items/capture/literature")
async def capture_literature_book(
    request: Request,
    title: str = Form(...),
    isbn: str = Form(default=""),
    author: str = Form(default=""),
    publisher: str = Form(default=""),
    year: str = Form(default=""),
    pages: str = Form(default=""),
    language: str = Form(default=""),
    short_description: str = Form(default=""),
    summary: str = Form(default=""),
    toc_url: str = Form(default=""),
    tags: str = Form(default=""),
    cover_path: str = Form(default=""),
    category_id: str = Form(default=""),
    category_slug: str = Form(default=""),
    storage_location_id: str = Form(default=""),
    default_storage_location_id: str = Form(default=""),
    initial_quantity: float = Form(default=1.0),
    photo: UploadFile | None = File(default=None),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("item:create")),
) -> Response:
    """Save a book from ISBN lookup or manual entry without any LLM call (Issue #30)."""
    from app.config import get_settings
    from app.services.literature_service import normalize_isbn, normalize_literature_tags

    await enforce_plugin_write_access(session, current_user, "literature")
    if not title.strip():
        raise HTTPException(status_code=422, detail="title required")
    norm_isbn = normalize_isbn(isbn) if isbn.strip() else None
    if isbn.strip() and norm_isbn is None:
        raise HTTPException(status_code=422, detail="Invalid ISBN")
    image_path = await _read_photo(photo)
    clean_cover = cover_path.strip()
    if image_path is None and _COVER_RE.match(clean_cover):
        if (get_settings().uploads_dir / clean_cover).exists():
            image_path = f"/uploads/{clean_cover}"
    pages_int = int(pages) if pages.strip().isdigit() else None
    clean_short = short_description.strip() or None
    clean_summary = summary.strip() or None
    clean_toc = toc_url.strip()
    if clean_toc and not clean_toc.startswith(("http://", "https://")):
        clean_toc = ""
    clean_tags = normalize_literature_tags(tags)
    attrs = {
        "isbn": norm_isbn,
        "author": author.strip() or None,
        "publisher": publisher.strip() or None,
        "year": year.strip() or None,
        "pages": pages_int,
        "language": language.strip() or None,
        "short_description": clean_short,
        "summary": clean_summary,
        "toc_url": clean_toc or None,
        "tags": clean_tags or None,
    }
    item_desc = clean_short or (f"{author.strip()} ({year.strip()})" if author.strip() and year.strip() else author.strip() or None)
    loc_int = int(storage_location_id) if storage_location_id.strip().isdigit() else None
    cat_int = int(category_id) if category_id.strip().isdigit() else None
    clean_cat_slug = category_slug.strip() or None
    if cat_int is not None:
        lit_cats = await InventoryService.list_categories(session, plugin_type="literature")
        if not any(c.id == cat_int for c in lit_cats):
            raise HTTPException(status_code=422, detail="Category does not belong to literature domain")
    elif clean_cat_slug:
        lit_cats = await InventoryService.list_categories(session, plugin_type="literature")
        if not any((c.slug or "").strip().lower() == clean_cat_slug.lower() for c in lit_cats):
            clean_cat_slug = "literature"
    else:
        clean_cat_slug = "literature"

    item = await InventoryService.create_item(
        session,
        name=title.strip()[:200],
        description=item_desc,
        user_id=current_user.id,
        plugin_type="literature",
        category_id=cat_int,
        category_slug=None if cat_int is not None else (clean_cat_slug or "literature"),
        allow_create_category=False,
        unit="pcs",
        storage_location_id=loc_int,
        initial_quantity=max(1.0, float(initial_quantity or 1)),
        attributes={k: v for k, v in attrs.items() if v is not None},
        image_path=image_path,
        preview_mode=ItemPreviewMode.UPLOAD if image_path else ItemPreviewMode.FOOTPRINT,
    )
    return _created_response(request, item.id)


async def _item_for_lending(
    session: AsyncSession, current_user: CurrentUserContext, item_id: int
) -> Item:
    item = await session.get(Item, item_id)
    if item is None or not get_plugin_loader_service().has_lending(item.plugin_type):
        raise HTTPException(status_code=404, detail="Lending is not enabled for this item")
    await enforce_plugin_write_access(session, current_user, item.plugin_type)
    return item


@router.post("/items/{item_id}/lending/lend")
async def generic_lend(
    item_id: int,
    request: Request,
    borrower_id: str = Form(default=""),
    due_date: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("item:lend")),
) -> Response:
    await _item_for_lending(session, current_user, item_id)
    target = int(borrower_id) if borrower_id.strip().isdigit() else current_user.id
    try:
        await LendingService.lend(
            session,
            item_id=item_id,
            borrower_id=target,
            actor_id=current_user.id,
            due_date=due_date.strip() or None,
        )
    except LendingError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return await _respond(request, session, current_user, item_id)


@router.post("/items/{item_id}/lending/return")
async def generic_return(
    item_id: int,
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("item:lend")),
) -> Response:
    item = await _item_for_lending(session, current_user, item_id)
    if item.lent_to_user_id not in (None, current_user.id) and not current_user.has_permission("location:manage"):
        raise HTTPException(status_code=403, detail="Only the borrower or a maintainer can return this item")
    try:
        await LendingService.give_back(session, item_id=item_id, actor_id=current_user.id)
    except LendingError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return await _respond(request, session, current_user, item_id)


@router.post("/items/{item_id}/literature/lend")
async def literature_lend(
    item_id: int,
    request: Request,
    borrower_id: str = Form(default=""),
    due_date: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("item:lend")),
) -> Response:
    await _item_for(session, current_user, item_id, "literature")
    target = int(borrower_id) if borrower_id.strip().isdigit() else current_user.id
    try:
        await LiteratureLendingService.lend(
            session,
            item_id=item_id,
            borrower_id=target,
            actor_id=current_user.id,
            due_date=due_date.strip() or None,
        )
    except LendingError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return await _respond(request, session, current_user, item_id)


@router.post("/items/{item_id}/literature/return")
async def literature_return(
    item_id: int,
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("item:lend")),
) -> Response:
    item = await _item_for(session, current_user, item_id, "literature")
    if item.lent_to_user_id not in (None, current_user.id) and not current_user.has_permission("location:manage"):
        raise HTTPException(status_code=403, detail="Only the borrower or a maintainer can return this item")
    try:
        await LiteratureLendingService.give_back(session, item_id=item_id, actor_id=current_user.id)
    except LendingError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return await _respond(request, session, current_user, item_id)


@router.post("/items/{item_id}/literature/location")
async def literature_assign_or_move_location(
    item_id: int,
    request: Request,
    storage_location_id: int = Form(...),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("stock:adjust")),
) -> Response:
    """Assign or move a literature item cleanly to a single target shelf without leaving 0-qty phantom rows."""
    item = await _item_for(session, current_user, item_id, "literature")
    target_loc = await session.get(StorageLocation, storage_location_id)
    if target_loc is None:
        raise HTTPException(status_code=404, detail="Storage location not found")

    stocks = list(
        (
            await session.execute(
                select(ItemStock).where(ItemStock.item_id == item_id).order_by(ItemStock.id.asc())
            )
        ).scalars().all()
    )
    active_others = [s for s in stocks if s.storage_location_id != storage_location_id and s.quantity > 0]
    target_stock = next((s for s in stocks if s.storage_location_id == storage_location_id), None)

    if not active_others and target_stock is not None and target_stock.quantity > 0 and (item.unassigned_quantity or 0.0) <= 0:
        return await _respond(request, session, current_user, item_id)

    moved_qty = sum(float(s.quantity or 0.0) for s in active_others)
    target_qty = float(target_stock.quantity or 0.0) if target_stock is not None else 0.0
    unassigned_qty = max(0.0, float(item.unassigned_quantity or 0.0))
    desired_qty = max(1.0, moved_qty + target_qty + unassigned_qty)

    prev_names: list[str] = []
    for st in active_others:
        old_q = float(st.quantity or 0.0)
        prev_loc = await session.get(StorageLocation, st.storage_location_id)
        if prev_loc is not None:
            prev_names.append(f"{prev_loc.name} ({prev_loc.code})")
        st.quantity = 0.0
        st.updated_at = utcnow()
        session.add(
            StockTransaction(
                item_id=item_id,
                storage_location_id=st.storage_location_id,
                user_id=current_user.id,
                delta=-old_q,
                reason=TransactionReason.USAGE,
                note=f"[move] -> {target_loc.name} ({target_loc.code})"[:255],
            )
        )

    if target_stock is None:
        target_stock = ItemStock(
            item_id=item_id,
            storage_location_id=storage_location_id,
            quantity=desired_qty,
        )
        session.add(target_stock)
    else:
        target_stock.quantity = desired_qty
        target_stock.updated_at = utcnow()

    delta_target = desired_qty - target_qty
    if delta_target != 0.0:
        note = (
            f"[move] <- {', '.join(prev_names)}"
            if prev_names
            else f"[assign] -> {target_loc.name} ({target_loc.code})"
        )
        session.add(
            StockTransaction(
                item_id=item_id,
                storage_location_id=storage_location_id,
                user_id=current_user.id,
                delta=delta_target,
                reason=TransactionReason.INVENTORY,
                note=note[:255],
            )
        )

    item.unassigned_quantity = 0.0
    item.updated_at = utcnow()
    await session.flush()
    await ItemEventService.record_event(
        session,
        item_id=item.id,
        event_type="location",
        summary=f"Moved to {target_loc.name} ({target_loc.code})",
        actor_user_id=current_user.id,
        details={"location_id": target_loc.id, "location_name": target_loc.name, "from_locations": prev_names},
    )
    await InventoryService.recalculate_restock_flag(session, item)
    await session.commit()
    return await _respond(request, session, current_user, item_id)


@router.post("/items/{item_id}/attributes/{attr_key}")
async def update_item_attribute_inline(
    item_id: int,
    attr_key: str,
    request: Request,
    value: str = Form(default=""),
    view_mode: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("item:edit")),
) -> Response:
    """Inline-update a single manifest-declared item attribute (e.g. rating, enum, boolean)."""
    item = await session.get(Item, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Item not found")
    await enforce_plugin_write_access(session, current_user, item.plugin_type)

    plugin = get_plugin_loader_service().get_plugin(item.plugin_type)
    attr_def = (
        next((a for a in plugin.attributes if a.key == attr_key), None)
        if plugin is not None
        else None
    )
    if attr_def is None:
        raise HTTPException(status_code=404, detail="Attribute not found")

    raw_val = value.strip()
    attrs = dict(item.attributes or {})
    if raw_val == "":
        attrs.pop(attr_key, None)
    else:
        atype = attr_def.attr_type
        if atype == "rating":
            try:
                parsed = int(raw_val)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail="Rating must be an integer") from exc
            if parsed < 1 or parsed > attr_def.max_rating:
                raise HTTPException(
                    status_code=422,
                    detail=f"Rating must be between 1 and {attr_def.max_rating}",
                )
            attrs[attr_key] = parsed
        elif atype in ("enum", "svg_badge") and attr_def.options:
            if raw_val not in attr_def.options:
                raise HTTPException(status_code=422, detail="Invalid option")
            attrs[attr_key] = raw_val
        elif atype in ("boolean", "bool"):
            low = raw_val.lower()
            if low in ("true", "1", "yes", "ja"):
                attrs[attr_key] = True
            elif low in ("false", "0", "no", "nein"):
                attrs[attr_key] = False
            else:
                raise HTTPException(status_code=422, detail="Invalid boolean value")
        elif atype in ("integer", "int"):
            try:
                attrs[attr_key] = int(raw_val)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail="Value must be an integer") from exc
        elif atype in ("number", "float"):
            try:
                attrs[attr_key] = float(raw_val)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail="Value must be a number") from exc
        else:
            attrs[attr_key] = raw_val

    item.attributes = attrs
    item.updated_at = utcnow()
    await session.commit()

    if request.headers.get("HX-Request") == "true" and view_mode == "inventory_row":
        return await _render_inventory_row_response(request, session, current_user, item_id)
    return await _respond(request, session, current_user, item_id)


@router.post("/items/{item_id}/rate")
async def rate_item_endpoint(
    item_id: int,
    request: Request,
    score: int = Form(...),
    view_mode: str = Form(default=""),
    widget_id: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("item:read")),
) -> Response:
    """Submit, update, or clear (score=0) the current user's community rating."""
    item = await session.get(Item, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Item not found")
    if not current_user.can_access_plugin(item.plugin_type):
        raise HTTPException(status_code=403, detail="Plugin access denied")
    try:
        summary = await RatingService.rate_item(
            session,
            item_id=item_id,
            user_id=current_user.id,
            score=score,
        )
    except RatingError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    await session.commit()

    if request.headers.get("HX-Request") == "true" and view_mode == "inventory_row":
        return await _render_inventory_row_response(request, session, current_user, item_id)
    if request.headers.get("HX-Request") == "true" and view_mode in (
        "rating_widget",
        "rating_widget_compact",
        "drawer_rating_widget",
    ):
        from app.routers.views import _base_context, _resolve_view_locale, templates

        await _resolve_view_locale(request, session, current_user)
        is_compact = view_mode == "rating_widget_compact"
        extra_ctx: dict[str, object] = {
            "item": item,
            "item_rating_summary": summary,
            "rating_widget_full": not is_compact,
            "rating_hx_mode": view_mode,
        }
        if view_mode == "drawer_rating_widget":
            eff_widget_id = f"community-rating-drawer-{item_id}"
            extra_ctx["rating_widget_id"] = eff_widget_id
            extra_ctx["rating_hx_target"] = f"#{eff_widget_id}"
        elif widget_id.strip():
            eff_widget_id = widget_id.strip()
            extra_ctx["rating_widget_id"] = eff_widget_id
            extra_ctx["rating_hx_target"] = f"#{eff_widget_id}"
        ctx = await _base_context(request, session, current_user, **extra_ctx)
        resp = templates.TemplateResponse(request, "partials/community_rating.html", ctx)
        resp.headers["HX-Trigger"] = "beakerItemUpdated"
        return resp
    return await _respond(request, session, current_user, item_id)


@router.get("/api/plugins/{domain}/badges/{badge_name}")
async def get_plugin_badge_svg(
    domain: str,
    badge_name: str,
    _current_user: CurrentUserContext = Depends(get_current_user),
) -> Response:
    """Serve a plugin-local SVG badge asset safely."""
    badge_file = get_plugin_loader_service().resolve_badge_file(domain, badge_name)
    if badge_file is None:
        raise HTTPException(status_code=404, detail="Badge not found")
    return Response(
        content=badge_file.read_bytes(),
        media_type="image/svg+xml",
        headers={
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "public, max-age=3600",
        },
    )


# ------------------------------------------------------------------ Unified Lookup Registry
@router.get("/api/v1/lookup/providers")
async def list_lookup_providers_api(
    domain: str | None = None,
    _user: CurrentUserContext = Depends(get_current_user),
) -> JSONResponse:
    """List registered LookupProvider definitions (optionally filtered by domain)."""
    from app.services.lookup_service import get_lookup_registry

    providers = get_lookup_registry().list_providers(domain=domain)
    return JSONResponse({"providers": providers}, headers={"Cache-Control": "no-store"})


@router.get("/api/v1/lookup/{provider}")
async def run_lookup_provider_api(
    provider: str,
    q: str = "",
    domain: str | None = None,
    refresh: bool = False,
    stage_image: bool = False,
    session: AsyncSession = Depends(get_session),
    _user: CurrentUserContext = Depends(require_permission("item:create")),
) -> JSONResponse:
    """Execute a registered LookupProvider and return normalized metadata + image."""
    from app.services.lookup_service import (
        LookupProviderNotFoundError,
        get_lookup_registry,
        stage_remote_image,
    )

    query = (q or "").strip()
    if not query:
        raise HTTPException(status_code=422, detail="Query parameter 'q' is required")
    registry = get_lookup_registry()
    try:
        result = await registry.lookup(
            session,
            provider,
            query,
            domain=domain,
            options={"refresh": refresh},
        )
    except LookupProviderNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    payload = result.to_dict()
    if stage_image and result.found and not result.local_image_path and result.image_url:
        local_staged = await stage_remote_image(result.image_url)
        if local_staged:
            payload["staged_image_url"] = local_staged
    return JSONResponse(payload, headers={"Cache-Control": "no-store"})


# ------------------------------------------------------------------ Item Lifecycle / Event Log (#67)
@router.get("/items/{item_id}/events")
async def list_item_events_endpoint(
    item_id: int,
    request: Request,
    event_type: str | None = None,
    limit: int = 30,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("item:read")),
) -> Response:
    """List lifecycle events for an item as JSON or HTMX timeline partial."""
    item = await session.get(Item, item_id)
    if item is None or item.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Item not found")
    if not current_user.can_access_plugin(item.plugin_type):
        raise HTTPException(status_code=403, detail="Plugin access denied")

    timeline = await ItemEventService.list_timeline(
        session, item_id=item_id, event_type=event_type, limit=min(max(1, limit), 100)
    )
    if request.headers.get("HX-Request") == "true":
        from app.routers.views import _base_context, _resolve_view_locale, templates

        await _resolve_view_locale(request, session, current_user)
        ctx = await _base_context(
            request,
            session,
            current_user,
            item=item,
            item_timeline=timeline,
            item_event_types=ItemEventService.MANUAL_EVENT_TYPES,
        )
        return templates.TemplateResponse(request, "partials/_item_timeline.html", ctx)
    serialized = [
        {k: v for k, v in ev.items() if k != "created_at"}
        for ev in timeline
    ]
    return JSONResponse({"item_id": item_id, "events": serialized}, headers={"Cache-Control": "no-store"})


@router.post("/items/{item_id}/events")
async def create_item_event_endpoint(
    item_id: int,
    request: Request,
    event_type: str = Form(...),
    summary: str = Form(...),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(
        require_any_permission("item:update", "stock:adjust")
    ),
) -> Response:
    """Record a manual lifecycle event (maintenance, calibration, status, note) for an item."""
    item = await session.get(Item, item_id)
    if item is None or item.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Item not found")
    await enforce_plugin_write_access(session, current_user, item.plugin_type)

    clean_type = (event_type or "").strip().lower()
    if clean_type not in ItemEventService.MANUAL_EVENT_TYPES:
        raise HTTPException(
            status_code=422,
            detail=f"Manual event_type must be one of: {', '.join(ItemEventService.MANUAL_EVENT_TYPES)}",
        )
    try:
        ev = await ItemEventService.record_event(
            session,
            item_id=item_id,
            event_type=clean_type,
            summary=summary,
            actor_user_id=current_user.id,
            commit=True,
        )
    except ItemEventError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    if request.headers.get("HX-Request") == "true":
        from app.routers.views import _base_context, _resolve_view_locale, templates

        await _resolve_view_locale(request, session, current_user)
        timeline = await ItemEventService.list_timeline(session, item_id=item_id, limit=30)
        ctx = await _base_context(
            request,
            session,
            current_user,
            item=item,
            item_timeline=timeline,
            item_event_types=ItemEventService.MANUAL_EVENT_TYPES,
        )
        return templates.TemplateResponse(request, "partials/_item_timeline.html", ctx)

    return JSONResponse(
        {
            "id": ev.id,
            "item_id": ev.item_id,
            "event_type": ev.event_type,
            "summary": ev.summary,
            "actor_user_id": ev.actor_user_id,
        },
        status_code=201,
    )
