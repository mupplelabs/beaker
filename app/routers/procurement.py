"""Sprint 3C routes: distributor APIs, regional price search (#18) and DatasheetProvider (#31)."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import get_session
from app.models import Item
from app.routers.views import _admin_context, _resolve_view_locale, templates
from app.services import CurrentUserContext, get_i18n_service, require_permission
from app.services.datasheet_provider import (
    SAFE_FILENAME_RE,
    DatasheetProvider,
    local_datasheet_available,
)
from app.services.distributors import PROVIDERS, get_client, search_all
from app.services.distributors.config import (
    get_effective_distributor_config,
    save_distributor_settings,
)
from app.services.price_search_service import PriceSearchService, item_search_query

router = APIRouter(tags=["procurement"])

templates.env.globals["datasheet_offline"] = local_datasheet_available

_SCOPE_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789-")


def _scope(raw: str) -> str:
    clean = (raw or "p").strip().lower()[:16]
    return clean if clean and set(clean) <= _SCOPE_CHARS else "p"


async def _light_ctx(
    request: Request, session: AsyncSession, current_user: CurrentUserContext, **extra: Any
) -> dict[str, Any]:
    locale = await _resolve_view_locale(request, session, current_user)
    ctx: dict[str, Any] = {
        "request": request,
        "current_user": current_user,
        "locale": locale,
        "t": get_i18n_service().make_translator(locale),
    }
    ctx.update(extra)
    return ctx


async def _get_item(session: AsyncSession, item_id: int) -> Item:
    item = await session.get(Item, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Item not found")
    return item


# --------------------------------------------------------------------------- /admin
@router.post("/admin/settings/distributors")
async def save_distributor_settings_form(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> Response:
    form = {k: str(v) for k, v in (await request.form()).items()}
    error = ""
    try:
        await save_distributor_settings(session, form=form, user_id=current_user.id)
    except ValueError as exc:
        error = str(exc)
    if request.headers.get("HX-Request") == "true":
        ctx = await _admin_context(
            request, session, current_user, tab="distributors",
            saved="" if error else "distributors", error=error,
        )
        return templates.TemplateResponse(request, "partials/admin_tab_distributors.html", ctx)
    suffix = f"error={quote(error)}" if error else "saved=distributors"
    return RedirectResponse(url=f"/admin?tab=distributors&{suffix}", status_code=303)


@router.post("/admin/distributors/{provider}/test", response_class=HTMLResponse)
async def test_distributor_connection(
    request: Request,
    provider: str,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> HTMLResponse:
    if provider not in PROVIDERS:
        raise HTTPException(status_code=404, detail="Unknown distributor")
    cfg = await get_effective_distributor_config(session)
    outcome = await get_client(provider, cfg).test_connection()
    ctx = await _light_ctx(request, session, current_user, dist_test_outcome=outcome)
    return templates.TemplateResponse(request, "partials/distributor_test_result.html", ctx)


# --------------------------------------------------------------------------- price search (#18)
@router.get("/items/{item_id}/prices", response_class=HTMLResponse)
async def item_price_comparison(
    request: Request,
    item_id: int,
    scope: str = Query(default="p"),
    web: int = Query(default=0),
    q: str = Query(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("item:read")),
) -> HTMLResponse:
    item = await _get_item(session, item_id)
    cfg = await get_effective_distributor_config(session)
    query = q.strip()[:120] or item_search_query(item)
    comparison = await PriceSearchService.check_prices(
        query, cfg, include_distributors=not bool(web), include_web=True
    )
    ctx = await _light_ctx(
        request, session, current_user,
        item=item, comparison=comparison, pp=_scope(scope), web_only=bool(web),
    )
    return templates.TemplateResponse(request, "partials/price_comparison.html", ctx)


@router.get("/api/v1/items/{item_id}/prices")
async def item_price_comparison_json(
    item_id: int,
    web: int = Query(default=0),
    session: AsyncSession = Depends(get_session),
    _user: CurrentUserContext = Depends(require_permission("item:read")),
) -> JSONResponse:
    item = await _get_item(session, item_id)
    cfg = await get_effective_distributor_config(session)
    cmp = await PriceSearchService.check_prices(
        item_search_query(item), cfg, include_distributors=not bool(web)
    )
    return JSONResponse(_comparison_json(cmp))


@router.get("/api/v1/distributors/search")
async def distributor_search_json(
    q: str = Query(..., min_length=1, max_length=120),
    limit: int = Query(default=5, ge=1, le=25),
    session: AsyncSession = Depends(get_session),
    _user: CurrentUserContext = Depends(require_permission("item:read")),
) -> JSONResponse:
    cfg = await get_effective_distributor_config(session)
    results = await search_all(q, cfg, limit=limit)
    return JSONResponse({"query": q, "providers": [r.model_dump() for r in results]})


def _comparison_json(cmp: Any) -> dict[str, Any]:
    return {
        "query": cmp.query,
        "country": cmp.country,
        "currency": cmp.currency,
        "offers": [o.model_dump() for o in cmp.offers],
        "providers": [
            {"provider": r.provider, "configured": r.configured, "ok": r.ok, "error": r.error}
            for r in cmp.providers
        ],
        "web_hits": [h.__dict__ for h in cmp.web_hits],
        "shop_links": [s.__dict__ for s in cmp.shop_links],
    }


# --------------------------------------------------------------------------- datasheets (#31)
async def _datasheet_action(
    session: AsyncSession, current_user: CurrentUserContext, item: Item, action: str
):
    cfg = await get_effective_distributor_config(session)
    provider = DatasheetProvider(cfg)
    if action == "cache":
        if not current_user.has_permission("item:update"):
            raise HTTPException(status_code=403, detail="Missing permission: item:update")
        return await provider.cache_for_item(session, item)
    persist = current_user.has_permission("item:update")
    return await provider.find_for_item(session, item, persist=persist)


@router.post("/items/{item_id}/datasheet/{action}", response_class=HTMLResponse)
async def item_datasheet_htmx(
    request: Request,
    item_id: int,
    action: str,
    scope: str = Query(default="p"),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("item:read")),
) -> HTMLResponse:
    if action not in ("find", "cache"):
        raise HTTPException(status_code=404, detail="Unknown action")
    item = await _get_item(session, item_id)
    outcome = await _datasheet_action(session, current_user, item, action)
    ctx = await _light_ctx(
        request, session, current_user,
        item=item, attrs=item.attributes or {}, ds_outcome=outcome, pp=_scope(scope),
    )
    return templates.TemplateResponse(request, "partials/datasheet_panel.html", ctx)


@router.post("/api/v1/items/{item_id}/datasheet/{action}")
async def item_datasheet_json(
    item_id: int,
    action: str,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("item:read")),
) -> JSONResponse:
    if action not in ("find", "cache"):
        raise HTTPException(status_code=404, detail="Unknown action")
    item = await _get_item(session, item_id)
    outcome = await _datasheet_action(session, current_user, item, action)
    payload = outcome.to_dict(item)
    payload["offline"] = local_datasheet_available(item.attributes or {})
    return JSONResponse(payload)


@router.get("/api/v1/datasheets/lookup")
async def datasheet_lookup_json(
    mpn: str = Query(..., min_length=1, max_length=120),
    manufacturer: str = Query(default=""),
    session: AsyncSession = Depends(get_session),
    _user: CurrentUserContext = Depends(require_permission("item:read")),
) -> JSONResponse:
    cfg = await get_effective_distributor_config(session)
    lookup = await DatasheetProvider(cfg).find(mpn, manufacturer=manufacturer or None)
    return JSONResponse(lookup.to_dict())


@router.get("/attachments/datasheets/{filename}")
async def serve_cached_datasheet(
    filename: str,
    _user: CurrentUserContext = Depends(require_permission("item:read")),
) -> FileResponse:
    if not SAFE_FILENAME_RE.match(filename):
        raise HTTPException(status_code=404, detail="Not found")
    path = get_settings().datasheets_dir / filename
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Not found")
    return FileResponse(
        path,
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{filename}"'},
    )
