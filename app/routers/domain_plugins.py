"""Phase 3B domain plugin routes: Filament (#28) and Literature (#30)."""

from __future__ import annotations

from functools import lru_cache
from typing import Any

from fastapi import APIRouter, Body, Depends, Form, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_session
from app.models import Item
from app.routers.views import _render_item_drawer_response
from app.services import (
    CurrentUserContext,
    enforce_plugin_write_access,
    require_permission,
)
from app.services.filament_service import FilamentService
from app.services.literature_service import (
    LendingError,
    LiteratureLendingService,
    LiteratureLookupService,
)
from plugins.filament.schema import QUICK_CONSUME_GRAMS, lookup_ean, parse_rfid_payload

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
    _user: CurrentUserContext = Depends(require_permission("item:read")),
) -> JSONResponse:
    return JSONResponse(lookup_ean(ean, hint_text=hint))


@router.post("/api/v1/filament/rfid/parse")
async def filament_rfid_parse(
    payload: Any = Body(..., embed=True),
    _user: CurrentUserContext = Depends(require_permission("item:read")),
) -> JSONResponse:
    return JSONResponse(parse_rfid_payload(payload))


@router.get("/api/v1/filament/quick-grams")
async def filament_quick_grams(
    _user: CurrentUserContext = Depends(require_permission("item:read")),
) -> JSONResponse:
    return JSONResponse({"grams": list(QUICK_CONSUME_GRAMS)})


# ------------------------------------------------------------------ Literature (#30)
@router.get("/api/v1/literature/isbn/{isbn}")
async def literature_isbn_lookup(
    isbn: str,
    _user: CurrentUserContext = Depends(require_permission("item:create")),
) -> JSONResponse:
    svc = get_literature_lookup_service()
    from app.services.literature_service import normalize_isbn

    if normalize_isbn(isbn) is None:
        raise HTTPException(status_code=422, detail="Invalid ISBN")
    meta = await svc.lookup(isbn)
    if meta is None:
        raise HTTPException(status_code=404, detail="ISBN not found")
    return JSONResponse({**meta, "attributes": LiteratureLookupService.to_item_attributes(meta)})


@router.post("/items/{item_id}/literature/lend")
async def literature_lend(
    item_id: int,
    request: Request,
    borrower_id: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("item:lend")),
) -> Response:
    await _item_for(session, current_user, item_id, "literature")
    target = int(borrower_id) if borrower_id.strip().isdigit() else current_user.id
    try:
        await LiteratureLendingService.lend(
            session, item_id=item_id, borrower_id=target, actor_id=current_user.id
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
