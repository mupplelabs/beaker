"""Distributor API plugins, configurable direct shop links (#18) and DatasheetProvider (#31)."""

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
from app.services.distributors import get_client, get_distributor_loader_service, search_all
from app.services.distributors.config import (
    _truthy,
    add_shop_link,
    delete_shop_link,
    get_effective_distributor_config,
    reset_shop_links,
    save_distributor_settings,
    set_distributor_enabled,
    toggle_shop_link,
    update_shop_link,
)
from app.services.price_search_service import PriceSearchService, item_search_query

router = APIRouter(tags=["procurement"])

templates.env.globals["datasheet_offline"] = local_datasheet_available
templates.env.globals["item_shop_links"] = (
    lambda item, cfg: PriceSearchService.build_shop_links(item_search_query(item), cfg)
    if cfg is not None
    else []
)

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


async def _admin_distributors_response(
    request: Request,
    session: AsyncSession,
    current_user: CurrentUserContext,
    *,
    saved: str = "distributors",
    error: str = "",
) -> Response:
    if request.headers.get("HX-Request") == "true":
        ctx = await _admin_context(
            request,
            session,
            current_user,
            tab="distributors",
            saved="" if error else saved,
            error=error,
        )
        return templates.TemplateResponse(request, "partials/admin_tab_distributors.html", ctx)
    suffix = f"error={quote(error)}" if error else f"saved={quote(saved)}"
    return RedirectResponse(url=f"/admin?tab=distributors&{suffix}", status_code=303)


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
    return await _admin_distributors_response(
        request, session, current_user, saved="distributors", error=error
    )


@router.post("/admin/distributors/reload")
async def reload_distributor_plugins_route(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> Response:
    get_distributor_loader_service().reload_plugins()
    return await _admin_distributors_response(
        request, session, current_user, saved="distributors_reloaded"
    )


@router.post("/admin/distributors/{provider}/toggle")
async def toggle_distributor_plugin_route(
    request: Request,
    provider: str,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> Response:
    form = {k: str(v) for k, v in (await request.form()).items()}
    explicit_enabled: bool | None = _truthy(form["enabled"]) if "enabled" in form else None
    error = ""
    try:
        await set_distributor_enabled(
            session,
            provider_id=provider,
            enabled=explicit_enabled,
            user_id=current_user.id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return await _admin_distributors_response(
        request, session, current_user, saved="distributor_toggled", error=error
    )


@router.post("/admin/distributors/{provider}/test", response_class=HTMLResponse)
async def test_distributor_connection(
    request: Request,
    provider: str,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> HTMLResponse:
    loader = get_distributor_loader_service()
    if loader.get_plugin(provider) is None:
        raise HTTPException(status_code=404, detail="Unknown distributor")
    cfg = await get_effective_distributor_config(session, loader=loader)
    outcome = await get_client(provider, cfg, loader=loader).test_connection()
    ctx = await _light_ctx(request, session, current_user, dist_test_outcome=outcome)
    return templates.TemplateResponse(request, "partials/distributor_test_result.html", ctx)


@router.post("/admin/distributors/shop-links")
async def add_custom_shop_link_route(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> Response:
    form = {k: str(v) for k, v in (await request.form()).items()}
    error = ""
    try:
        await add_shop_link(
            session,
            name=form.get("name", ""),
            domain=form.get("domain", ""),
            country=form.get("country", "DE") or "DE",
            search_url_template=form.get("search_url_template", ""),
            enabled=_truthy(form.get("enabled", "true")),
            user_id=current_user.id,
        )
    except ValueError as exc:
        error = str(exc)
    return await _admin_distributors_response(
        request, session, current_user, saved="shop_links", error=error
    )


@router.post("/admin/distributors/shop-links/reset")
async def reset_custom_shop_links_route(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> Response:
    await reset_shop_links(session, user_id=current_user.id)
    return await _admin_distributors_response(
        request, session, current_user, saved="shop_links"
    )


@router.post("/admin/distributors/shop-links/{shop_id}/update")
async def update_custom_shop_link_route(
    request: Request,
    shop_id: str,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> Response:
    form = {k: str(v) for k, v in (await request.form()).items()}
    enabled_val = (
        _truthy(form.get("enabled", "false"))
        if "present_enabled" in form
        else _truthy(form.get("enabled", "true"))
    )
    error = ""
    try:
        await update_shop_link(
            session,
            shop_id=shop_id,
            name=form.get("name", ""),
            domain=form.get("domain", ""),
            country=form.get("country", "DE") or "DE",
            search_url_template=form.get("search_url_template", ""),
            enabled=enabled_val,
            user_id=current_user.id,
        )
    except ValueError as exc:
        error = str(exc)
    return await _admin_distributors_response(
        request, session, current_user, saved="shop_links", error=error
    )


@router.post("/admin/distributors/shop-links/{shop_id}/toggle")
async def toggle_custom_shop_link_route(
    request: Request,
    shop_id: str,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> Response:
    form = {k: str(v) for k, v in (await request.form()).items()}
    explicit_enabled: bool | None = _truthy(form["enabled"]) if "enabled" in form else None
    error = ""
    try:
        await toggle_shop_link(
            session,
            shop_id=shop_id,
            enabled=explicit_enabled,
            user_id=current_user.id,
        )
    except ValueError as exc:
        error = str(exc)
    return await _admin_distributors_response(
        request, session, current_user, saved="shop_links", error=error
    )


@router.post("/admin/distributors/shop-links/{shop_id}/delete")
async def delete_custom_shop_link_route(
    request: Request,
    shop_id: str,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> Response:
    error = ""
    try:
        await delete_shop_link(session, shop_id=shop_id, user_id=current_user.id)
    except ValueError as exc:
        error = str(exc)
    return await _admin_distributors_response(
        request, session, current_user, saved="shop_links", error=error
    )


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
        request,
        session,
        current_user,
        item=item,
        comparison=comparison,
        pp=_scope(scope),
        web_only=bool(web),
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
        request,
        session,
        current_user,
        item=item,
        attrs=item.attributes or {},
        ds_outcome=outcome,
        pp=_scope(scope),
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


@router.get("/attachments/{rel_path:path}")
async def serve_cached_attachment_file(
    rel_path: str,
    _user: CurrentUserContext = Depends(require_permission("item:read")),
) -> FileResponse:
    base = get_settings().attachments_dir.resolve()
    target = (base / rel_path).resolve()
    if not str(target).startswith(str(base)) or not target.is_file():
        raise HTTPException(status_code=404, detail="Not found")
    mtype = "application/pdf" if target.suffix.lower() == ".pdf" else "application/octet-stream"
    return FileResponse(
        target,
        media_type=mtype,
        headers={"Content-Disposition": f'inline; filename="{target.name}"'},
    )


@router.get("/literature/files/{rel_path:path}")
async def serve_literature_ebook_file(
    rel_path: str,
    user: CurrentUserContext = Depends(require_permission("item:read")),
) -> FileResponse:
    if not user.can_access_plugin("literature"):
        raise HTTPException(status_code=403, detail="Plugin access denied: literature")
    base = get_settings().literature_dir.resolve()
    target = (base / rel_path).resolve()
    if not str(target).startswith(str(base)) or not target.is_file():
        raise HTTPException(status_code=404, detail="Not found")
    ext = target.suffix.lower()
    mtype = (
        "application/pdf"
        if ext == ".pdf"
        else ("application/epub+zip" if ext == ".epub" else "text/plain; charset=utf-8")
    )
    return FileResponse(
        target,
        media_type=mtype,
        headers={"Content-Disposition": f'inline; filename="{target.name}"'},
    )
