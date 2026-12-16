"""Pick-by-Light (ESP32 / ESP8266) HTMX routes and the /admin hardware settings tab."""

from __future__ import annotations

import json

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_session
from app.services import (
    CurrentUserContext,
    HardwareTriggerResult,
    InventoryService,
    LocationHardwareService,
    require_permission,
)
from app.routers.views import _admin_context, _base_context, templates

router = APIRouter(tags=["hardware"])


def _wants_html(request: Request) -> bool:
    return request.headers.get("HX-Request") == "true"


def _result_json(result: HardwareTriggerResult) -> dict[str, object]:
    return {
        "ok": result.ok,
        "location_id": result.location_id,
        "action": result.action,
        "message": result.message,
        "transport": result.transport,
        "endpoint": result.endpoint,
    }


async def _render_trigger_result(
    request: Request,
    session: AsyncSession,
    current_user: CurrentUserContext,
    results: list[HardwareTriggerResult],
) -> Response:
    lit_ids = [r.location_id for r in results if r.ok and r.action == "on" and r.location_id]
    if not _wants_html(request):
        return Response(
            content=json.dumps({"results": [_result_json(r) for r in results]}),
            media_type="application/json",
        )
    ctx = await _base_context(request, session, current_user, hw_results=results)
    resp = templates.TemplateResponse(request, "partials/hardware_trigger_result.html", ctx)
    if lit_ids:
        resp.headers["HX-Trigger"] = json.dumps({"beakerBinLit": {"locationIds": lit_ids}})
    return resp


@router.post("/hardware/locations/{location_id}/illuminate")
async def illuminate_location(
    location_id: int,
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("hardware:trigger")),
) -> Response:
    if await InventoryService.get_location(session, location_id) is None:
        raise HTTPException(status_code=404, detail="Storage location not found")
    result = await LocationHardwareService.illuminate_location(session, location_id)
    return await _render_trigger_result(request, session, current_user, [result])


@router.post("/hardware/locations/{location_id}/off")
async def turn_off_location(
    location_id: int,
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("hardware:trigger")),
) -> Response:
    """Called when a detail view closes (``?b=0``); also usable as an explicit 'off' button."""
    result = await LocationHardwareService.turn_off_location(session, location_id)
    if _wants_html(request):
        return await _render_trigger_result(request, session, current_user, [result])
    return Response(content=json.dumps(_result_json(result)), media_type="application/json")


@router.post("/locations/{location_id}/hardware")
async def save_location_hardware_config(
    location_id: int,
    host: str = Form(default=""),
    box: str = Form(default=""),
    leds: str = Form(default=""),
    color: str = Form(default=""),
    transport: str = Form(default=""),
    topic: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    _current_user: CurrentUserContext = Depends(require_permission("hardware:configure")),
) -> RedirectResponse:
    cfg = LocationHardwareService.build_location_config(
        host=host, box=box, leds=leds, color=color, transport=transport, topic=topic
    )
    try:
        await LocationHardwareService.save_location_config(session, location_id, cfg)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return RedirectResponse(url=f"/locations/{location_id}?saved=hardware", status_code=303)


@router.post("/admin/settings/hardware")
async def save_hardware_settings(
    request: Request,
    transport: str = Form(default="http"),
    default_host: str = Form(default=""),
    mqtt_host: str = Form(default=""),
    mqtt_port: int = Form(default=1883),
    mqtt_topic: str = Form(default=""),
    default_color: str = Form(default="#00e5ff"),
    auto_off_seconds: int = Form(default=30),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("hardware:configure")),
) -> Response:
    await LocationHardwareService.save_config(
        session,
        transport=transport,
        default_host=default_host,
        mqtt_host=mqtt_host,
        mqtt_port=mqtt_port,
        mqtt_topic=mqtt_topic,
        default_color=default_color,
        auto_off_seconds=auto_off_seconds,
        user_id=current_user.id,
    )
    if _wants_html(request):
        ctx = await _admin_context(request, session, current_user, tab="hardware", saved="hardware")
        return templates.TemplateResponse(request, "partials/admin_tab_hardware.html", ctx)
    return RedirectResponse(url="/admin?tab=hardware&saved=hardware", status_code=303)


@router.post("/admin/hardware/test")
async def test_hardware(
    request: Request,
    action: str = Form(default="off_all"),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("hardware:configure")),
) -> Response:
    if action == "test":
        results = [await LocationHardwareService.test_default_controller(session)]
    else:
        results = await LocationHardwareService.turn_off_all(session)
    if _wants_html(request):
        ctx = await _base_context(request, session, current_user, hw_results=results)
        return templates.TemplateResponse(request, "partials/hardware_trigger_result.html", ctx)
    return Response(
        content=json.dumps({"results": [_result_json(r) for r in results]}),
        media_type="application/json",
    )
