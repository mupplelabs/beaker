"""Customizable Workflow Dashboard layout persistence & declarative plugin widget endpoints."""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_session
from app.routers.views import _resolve_view_locale
from app.services import (
    CurrentUserContext,
    SettingsService,
    get_current_user,
    get_i18n_service,
)
from app.services.dashboard_widget_service import (
    WidgetNotFoundError,
    WidgetPermissionError,
    get_dashboard_widget_loader_service,
)

router = APIRouter(tags=["dashboard"])


class DashboardWidgetLayoutEntry(BaseModel):
    id: str
    visible: bool = True
    span: str = "half"
    config: dict[str, Any] = Field(default_factory=dict)


class DashboardLayoutSavePayload(BaseModel):
    preset: str = "custom"
    pinned_tool_ids: list[str] = Field(default_factory=list)
    widgets: list[DashboardWidgetLayoutEntry] = Field(default_factory=list)
    save_as_global_default: bool = False


def _can_customize_dashboard(user: CurrentUserContext) -> bool:
    if user.role.name == "guest":
        return False
    return user.has_permission("item:read")


@router.post("/dashboard/layout")
async def save_dashboard_layout_form(
    layout_json: str = Form(default=""),
    save_as_global_default: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> RedirectResponse:
    if not _can_customize_dashboard(current_user):
        raise HTTPException(
            status_code=403,
            detail="Authenticated user required to customize dashboard layout",
        )
    try:
        parsed = json.loads(layout_json) if layout_json.strip() else {}
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=422, detail="Invalid dashboard layout JSON") from exc

    as_global = save_as_global_default.strip().lower() in ("1", "true", "yes", "on")
    loader = get_dashboard_widget_loader_service()
    await loader.save_layout_for_user(
        session,
        current_user,
        parsed if isinstance(parsed, dict) else {},
        save_as_global_default=as_global,
    )
    return RedirectResponse(url="/?layout_saved=1", status_code=303)


@router.post("/dashboard/layout/preset")
async def apply_dashboard_preset_form(
    preset: str = Form(default="workshop_daily"),
    save_as_global_default: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> RedirectResponse:
    if not _can_customize_dashboard(current_user):
        raise HTTPException(
            status_code=403,
            detail="Authenticated user required to customize dashboard layout",
        )
    as_global = save_as_global_default.strip().lower() in ("1", "true", "yes", "on")
    loader = get_dashboard_widget_loader_service()
    preset_layout = loader.build_preset_layout(preset)
    await loader.save_layout_for_user(
        session,
        current_user,
        preset_layout,
        save_as_global_default=as_global,
    )
    return RedirectResponse(url="/?layout_saved=1", status_code=303)


@router.post("/dashboard/layout/reset")
async def reset_dashboard_layout_form(
    reset_global_default: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> RedirectResponse:
    if not _can_customize_dashboard(current_user):
        raise HTTPException(
            status_code=403,
            detail="Authenticated user required to reset dashboard layout",
        )
    as_global = reset_global_default.strip().lower() in ("1", "true", "yes", "on")
    loader = get_dashboard_widget_loader_service()
    await loader.reset_layout_for_user(
        session,
        current_user,
        reset_global_default=as_global,
    )
    return RedirectResponse(url="/?layout_reset=1", status_code=303)


@router.get("/api/dashboard/layout")
async def api_get_dashboard_layout(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> JSONResponse:
    if not current_user.has_permission("item:read"):
        raise HTTPException(status_code=403, detail="Missing required permission: item:read")

    plugin_states = await SettingsService.get_plugin_states(session)
    disabled_domains = {k for k, v in plugin_states.items() if not v}
    locale = await _resolve_view_locale(request, session, current_user)
    t_fn = get_i18n_service().make_translator(locale)
    loader = get_dashboard_widget_loader_service()
    layout, active_widgets, catalog_widgets = await loader.resolve_dashboard_widgets(
        session,
        user=current_user,
        locale=locale,
        t=t_fn,
        disabled_domains=disabled_domains,
    )
    return JSONResponse(
        {
            "layout": layout,
            "active_widget_ids": [w.id for w in active_widgets],
            "catalog": [
                {
                    "id": w.id,
                    "kind": w.kind,
                    "domain": w.domain,
                    "name": w.name,
                    "description": w.description,
                    "icon": w.icon,
                    "visible": w.visible,
                    "span": w.span,
                    "config": w.config,
                }
                for w in catalog_widgets
            ],
        }
    )


@router.post("/api/dashboard/layout")
async def api_save_dashboard_layout(
    payload: DashboardLayoutSavePayload,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> JSONResponse:
    if not _can_customize_dashboard(current_user):
        raise HTTPException(
            status_code=403,
            detail="Authenticated user required to customize dashboard layout",
        )
    loader = get_dashboard_widget_loader_service()
    raw_dict: dict[str, Any] = {
        "preset": payload.preset,
        "pinned_tool_ids": payload.pinned_tool_ids,
        "widgets": [w.model_dump() for w in payload.widgets],
    }
    saved = await loader.save_layout_for_user(
        session,
        current_user,
        raw_dict,
        save_as_global_default=payload.save_as_global_default,
    )
    return JSONResponse({"saved": True, "layout": saved})


@router.post("/api/dashboard/layout/reset")
async def api_reset_dashboard_layout(
    reset_global_default: bool = False,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> JSONResponse:
    if not _can_customize_dashboard(current_user):
        raise HTTPException(
            status_code=403,
            detail="Authenticated user required to reset dashboard layout",
        )
    loader = get_dashboard_widget_loader_service()
    effective = await loader.reset_layout_for_user(
        session,
        current_user,
        reset_global_default=reset_global_default,
    )
    return JSONResponse({"reset": True, "layout": effective})


@router.get("/api/widgets/{domain}/{widget_id}", response_class=HTMLResponse)
async def api_render_plugin_widget_card(
    domain: str,
    widget_id: str,
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> HTMLResponse:
    loader = get_dashboard_widget_loader_service()
    bundle = loader.get_plugin_widget(widget_id, domain=domain)
    if bundle is None:
        raise HTTPException(status_code=404, detail=f"Widget '{domain}/{widget_id}' not found")

    plugin_states = await SettingsService.get_plugin_states(session)
    disabled_domains = {k for k, v in plugin_states.items() if not v}
    locale = await _resolve_view_locale(request, session, current_user)
    t_fn = get_i18n_service().make_translator(locale)

    try:
        html_markup = await loader.render_plugin_widget_card(
            bundle,
            session=session,
            user=current_user,
            locale=locale,
            t=t_fn,
            disabled_domains=disabled_domains,
        )
    except WidgetNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except WidgetPermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc

    return HTMLResponse(str(html_markup))
