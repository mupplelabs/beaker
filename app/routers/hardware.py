"""Pick-by-Light (ESP32 / ESP8266) HTMX routes and the /admin hardware settings tab."""

from __future__ import annotations

import json
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_session
from app.models import AmsEventQueue, Item
from app.services import (
    CurrentUserContext,
    HardwareTriggerResult,
    InventoryService,
    LocationHardwareService,
    SettingsService,
    require_any_permission,
    require_permission,
)
from app.services.integrations import (
    BambuService,
    HomeAssistantService,
    MqttTransportError,
)
from app.routers.views import _admin_context, _base_context, templates

router = APIRouter(tags=["hardware"])


def _wants_html(request: Request) -> bool:
    return request.headers.get("HX-Request") == "true"


def _redirect_to_manual_capture(request: Request, capture_url: str) -> Response:
    if request.headers.get("HX-Request") == "true":
        return Response(status_code=200, headers={"HX-Redirect": capture_url})
    return RedirectResponse(url=capture_url, status_code=303)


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


def _as_bool(raw: str) -> bool:
    return (raw or "").strip().lower() in ("1", "true", "on", "yes")


@router.post("/admin/settings/bambu")
async def save_bambu_settings(
    request: Request,
    enabled: str = Form(default=""),
    host: str = Form(default=""),
    port: int = Form(default=8883),
    serial: str = Form(default=""),
    printer_name: str = Form(default=""),
    access_code: str = Form(default=""),
    clear_access_code: str = Form(default=""),
    tls: str = Form(default=""),
    tls_present: str = Form(default=""),
    unknown_spool_mode: str = Form(default="review_queue"),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("hardware:configure")),
) -> Response:
    use_tls = _as_bool(tls) if tls_present else True
    await SettingsService.save_bambu_settings(
        session,
        enabled=_as_bool(enabled),
        host=host,
        port=port,
        serial=serial,
        printer_name=printer_name,
        access_code=access_code if access_code else None,
        clear_access_code=_as_bool(clear_access_code),
        tls=use_tls,
        unknown_spool_mode=unknown_spool_mode,
        user_id=current_user.id,
    )
    BambuService.notify_poll_settings_changed()
    if _wants_html(request):
        ctx = await _admin_context(request, session, current_user, tab="hardware", saved="bambu")
        return templates.TemplateResponse(request, "partials/admin_tab_hardware.html", ctx)
    return RedirectResponse(url="/admin?tab=hardware&saved=bambu", status_code=303)


@router.post("/admin/settings/bambu/polling")
async def save_bambu_polling_settings(
    request: Request,
    poll_interval_seconds: str = Form(default="60"),
    unknown_spool_mode: str = Form(default="review_queue"),
    default_storage_location_id: str = Form(default=""),
    ftps_gcode_tracking_enabled: bool = Form(default=False),
    deduct_on_failed: bool = Form(default=False),
    ftps_include_rfid_spools: bool = Form(default=False),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("hardware:configure")),
) -> Response:
    try:
        saved_interval = await SettingsService.save_bambu_poll_settings(
            session,
            poll_interval_seconds=poll_interval_seconds,
            unknown_spool_mode=unknown_spool_mode,
            default_storage_location_id=default_storage_location_id,
            user_id=current_user.id,
        )
        await SettingsService.update_many(
            session,
            {
                "bambu.ftps_gcode_tracking_enabled": bool(ftps_gcode_tracking_enabled),
                "bambu.deduct_on_failed": bool(deduct_on_failed),
                "bambu.ftps_include_rfid_spools": bool(ftps_include_rfid_spools),
            },
            user_id=current_user.id,
        )
    except ValueError as exc:
        if _wants_html(request):
            ctx = await _admin_context(
                request, session, current_user, tab="hardware", error=f"Bambu Polling: {exc}"
            )
            return templates.TemplateResponse(request, "partials/admin_tab_hardware.html", ctx, status_code=422)
        return JSONResponse(status_code=422, content={"ok": False, "detail": str(exc)})

    BambuService.notify_poll_settings_changed()
    if _wants_html(request):
        ctx = await _admin_context(request, session, current_user, tab="hardware", saved="bambu")
        return templates.TemplateResponse(request, "partials/admin_tab_hardware.html", ctx)
    if "application/json" in (request.headers.get("accept") or "").lower():
        return JSONResponse(content={"ok": True, "poll_interval_seconds": saved_interval})
    return RedirectResponse(url="/admin?tab=hardware&saved=bambu", status_code=303)


@router.post("/admin/integrations/bambu/profile-cache/update")
async def update_bambu_profile_cache_route(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("hardware:configure")),
) -> Response:
    from plugins.filament.bambu_profiles import BambuProfileCacheService

    rows = await SettingsService.get_all_db_rows(session)
    custom_url = ""
    if "bambu.profile_cache_url" in rows and rows["bambu.profile_cache_url"].value_json:
        custom_url = str(rows["bambu.profile_cache_url"].value_json).strip()

    res = await BambuProfileCacheService().sync_profiles(url=custom_url or None)
    if res.ok:
        await SettingsService.update_many(
            session,
            {
                "bambu.profile_cache_count": res.count,
                "bambu.profile_cache_last_synced_at": res.synced_at,
            },
            user_id=current_user.id,
        )
        if _wants_html(request):
            ctx = await _admin_context(
                request, session, current_user, tab="hardware", saved="bambu_profile_cache"
            )
            return templates.TemplateResponse(request, "partials/admin_tab_hardware.html", ctx)
        if "application/json" in (request.headers.get("accept") or "").lower():
            return JSONResponse(
                content={"ok": True, "count": res.count, "last_synced_at": res.synced_at}
            )
        return RedirectResponse(url="/admin?tab=hardware&saved=bambu_profile_cache", status_code=303)

    err_msg = res.error or "BBL Filament Profile Cache update failed"
    if _wants_html(request):
        ctx = await _admin_context(
            request, session, current_user, tab="hardware", error=err_msg
        )
        return templates.TemplateResponse(
            request, "partials/admin_tab_hardware.html", ctx, status_code=502
        )
    if "application/json" in (request.headers.get("accept") or "").lower():
        return JSONResponse(status_code=502, content={"ok": False, "detail": err_msg})
    return RedirectResponse(url=f"/admin?tab=hardware&error={quote(err_msg)}", status_code=303)


@router.post("/admin/integrations/bambu/printers")
async def create_bambu_printer_route(
    request: Request,
    name: str = Form(default=""),
    nickname: str | None = Form(default=None),
    host: str = Form(default=""),
    port: int = Form(default=8883),
    serial_number: str = Form(default=""),
    access_code: str = Form(default=""),
    tls: str = Form(default=""),
    tls_present: str = Form(default=""),
    enabled: str = Form(default=""),
    enabled_present: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("hardware:configure")),
) -> Response:
    use_tls = _as_bool(tls) if tls_present else True
    is_enabled = _as_bool(enabled) if enabled_present else (_as_bool(enabled) if enabled else True)
    try:
        printer = await SettingsService.create_bambu_printer(
            session,
            name=name,
            nickname=nickname,
            host=host,
            port=port,
            serial_number=serial_number,
            access_code=access_code,
            tls=use_tls,
            enabled=is_enabled,
            user_id=current_user.id,
        )
    except ValueError as exc:
        if _wants_html(request):
            ctx = await _admin_context(
                request, session, current_user, tab="hardware", error=f"Bambu Printer: {exc}"
            )
            return templates.TemplateResponse(request, "partials/admin_tab_hardware.html", ctx, status_code=422)
        return JSONResponse(status_code=422, content={"ok": False, "detail": str(exc)})

    BambuService.notify_poll_settings_changed()
    if _wants_html(request):
        ctx = await _admin_context(request, session, current_user, tab="hardware", saved="bambu")
        return templates.TemplateResponse(request, "partials/admin_tab_hardware.html", ctx)
    if "application/json" in (request.headers.get("accept") or "").lower():
        view = SettingsService._printer_to_view(printer)
        return JSONResponse(
            content={
                "ok": True,
                "printer": {
                    "id": view.id,
                    "printer_id": view.printer_id,
                    "name": view.name,
                    "nickname": view.nickname,
                    "display_name": view.display_name,
                    "host": view.host,
                    "port": view.port,
                    "tls": view.tls,
                    "serial_number": view.serial_number,
                    "has_access_code": view.has_access_code,
                    "enabled": view.enabled,
                },
            }
        )
    return RedirectResponse(url="/admin?tab=hardware&saved=bambu", status_code=303)


@router.post("/admin/integrations/bambu/printers/{printer_id}")
async def update_bambu_printer_route(
    printer_id: str,
    request: Request,
    name: str = Form(default=""),
    nickname: str = Form(default=""),
    nickname_present: str = Form(default=""),
    host: str = Form(default=""),
    port: int = Form(default=8883),
    serial_number: str = Form(default=""),
    access_code: str = Form(default=""),
    clear_access_code: str = Form(default=""),
    tls: str = Form(default=""),
    tls_present: str = Form(default=""),
    enabled: str = Form(default=""),
    enabled_present: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("hardware:configure")),
) -> Response:
    use_tls = _as_bool(tls) if tls_present else True
    next_enabled: bool | None = _as_bool(enabled) if enabled_present else (_as_bool(enabled) if enabled else None)
    form_data = await request.form()
    resolved_nickname: str | None = (
        nickname if (nickname_present or "nickname" in form_data) else None
    )
    try:
        printer = await SettingsService.update_bambu_printer(
            session,
            printer_id,
            name=name,
            nickname=resolved_nickname,
            host=host,
            port=port,
            serial_number=serial_number,
            access_code=access_code if access_code else None,
            clear_access_code=_as_bool(clear_access_code),
            tls=use_tls,
            enabled=next_enabled,
            user_id=current_user.id,
        )
    except ValueError as exc:
        if _wants_html(request):
            ctx = await _admin_context(
                request, session, current_user, tab="hardware", error=f"Bambu Printer: {exc}"
            )
            return templates.TemplateResponse(request, "partials/admin_tab_hardware.html", ctx, status_code=422)
        return JSONResponse(status_code=404 if "not found" in str(exc).lower() else 422, content={"ok": False, "detail": str(exc)})

    BambuService.notify_poll_settings_changed()
    if _wants_html(request):
        ctx = await _admin_context(request, session, current_user, tab="hardware", saved="bambu")
        return templates.TemplateResponse(request, "partials/admin_tab_hardware.html", ctx)
    if "application/json" in (request.headers.get("accept") or "").lower():
        view = SettingsService._printer_to_view(printer)
        return JSONResponse(
            content={
                "ok": True,
                "printer": {
                    "id": view.id,
                    "printer_id": view.printer_id,
                    "name": view.name,
                    "nickname": view.nickname,
                    "display_name": view.display_name,
                    "host": view.host,
                    "port": view.port,
                    "tls": view.tls,
                    "serial_number": view.serial_number,
                    "has_access_code": view.has_access_code,
                    "enabled": view.enabled,
                },
            }
        )
    return RedirectResponse(url="/admin?tab=hardware&saved=bambu", status_code=303)


@router.post("/admin/integrations/bambu/printers/{printer_id}/toggle")
async def toggle_bambu_printer_route(
    printer_id: str,
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("hardware:configure")),
) -> Response:
    try:
        printer = await SettingsService.toggle_bambu_printer(session, printer_id)
    except ValueError as exc:
        if _wants_html(request):
            ctx = await _admin_context(
                request, session, current_user, tab="hardware", error=f"Bambu Printer: {exc}"
            )
            return templates.TemplateResponse(request, "partials/admin_tab_hardware.html", ctx, status_code=404)
        return JSONResponse(status_code=404, content={"ok": False, "detail": str(exc)})

    BambuService.notify_poll_settings_changed()
    if _wants_html(request):
        ctx = await _admin_context(request, session, current_user, tab="hardware", saved="bambu")
        return templates.TemplateResponse(request, "partials/admin_tab_hardware.html", ctx)
    return JSONResponse(content={"ok": True, "printer_id": printer.printer_id, "enabled": printer.enabled})


@router.post("/admin/integrations/bambu/printers/{printer_id}/delete")
async def delete_bambu_printer_route(
    printer_id: str,
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("hardware:configure")),
) -> Response:
    try:
        await SettingsService.delete_bambu_printer(session, printer_id, user_id=current_user.id)
    except ValueError as exc:
        if _wants_html(request):
            ctx = await _admin_context(
                request, session, current_user, tab="hardware", error=f"Bambu Printer: {exc}"
            )
            return templates.TemplateResponse(request, "partials/admin_tab_hardware.html", ctx, status_code=404)
        return JSONResponse(status_code=404, content={"ok": False, "detail": str(exc)})

    BambuService.notify_poll_settings_changed()
    if _wants_html(request):
        ctx = await _admin_context(request, session, current_user, tab="hardware", saved="bambu")
        return templates.TemplateResponse(request, "partials/admin_tab_hardware.html", ctx)
    return JSONResponse(content={"ok": True})


@router.post("/admin/integrations/bambu/printers/{printer_id}/sync")
async def sync_single_bambu_printer_route(
    printer_id: str,
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(
        require_any_permission("hardware:configure", "item:create", "stock:adjust")
    ),
) -> Response:
    try:
        snapshot = await BambuService.poll_printer_once(
            session,
            printer_id=printer_id,
            actor_user_id=current_user.id,
            force=True,
        )
    except (MqttTransportError, ValueError, RuntimeError) as exc:
        if _wants_html(request):
            ctx = await _admin_context(
                request, session, current_user, tab="hardware", error=f"Bambu AMS: {exc}"
            )
            return templates.TemplateResponse(request, "partials/admin_tab_hardware.html", ctx)
        return JSONResponse(status_code=502, content={"ok": False, "detail": str(exc)})

    if _wants_html(request):
        ctx = await _admin_context(
            request, session, current_user, tab="hardware", saved="bambu_synced"
        )
        return templates.TemplateResponse(request, "partials/admin_tab_hardware.html", ctx)
    return JSONResponse(content={"ok": True, "ams": snapshot.to_dict()})


@router.post("/admin/integrations/bambu/sync-all")
async def sync_all_bambu_printers_route(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(
        require_any_permission("hardware:configure", "item:create", "stock:adjust")
    ),
) -> Response:
    from app.services.integrations.ams_sync_service import AmsSyncService

    results = await AmsSyncService.poll_all_printers(session, actor_user_id=current_user.id)
    errors = [r for r in results if not r["ok"]]
    if _wants_html(request):
        if errors and len(errors) == len(results):
            err_msg = "; ".join(f"{r['name']}: {r['error']}" for r in errors[:3])
            ctx = await _admin_context(
                request, session, current_user, tab="hardware", error=f"Bambu AMS: {err_msg}"
            )
        else:
            ctx = await _admin_context(
                request, session, current_user, tab="hardware", saved="bambu_synced"
            )
        return templates.TemplateResponse(request, "partials/admin_tab_hardware.html", ctx)
    return JSONResponse(content={"ok": not errors, "results": results})


def _wants_capture_ams_panel(request: Request, source: str = "") -> bool:
    if (source or "").strip().lower() in {"capture", "inventory"}:
        return True
    return (request.headers.get("HX-Target") or "").strip() == "capture-ams-panel"


async def _capture_ams_context(
    request: Request,
    session: AsyncSession,
    current_user: CurrentUserContext,
    *,
    saved: str = "",
    error: str = "",
) -> dict[str, Any]:
    from app.services.integrations.ams_sync_service import AmsSyncService

    bambu_cfg = await SettingsService.get_effective_bambu_config(session)
    bambu_ams_enabled = bool(bambu_cfg.enabled and (bambu_cfg.host or "").strip())
    snapshots = (
        await BambuService.get_all_ams_snapshots(session, include_when_disabled=False)
        if bambu_ams_enabled
        else []
    )
    pending_events = await AmsSyncService.list_pending_events(session) if bambu_ams_enabled else []
    printer_names = await SettingsService.get_bambu_printer_name_map(session)
    if (
        not printer_names
        and bambu_cfg.printers_count == 0
        and bambu_cfg.printer_name
        and bambu_cfg.printer_name != bambu_cfg.serial
    ):
        printer_names = {(bambu_cfg.serial or "default"): bambu_cfg.printer_name}
    ams_units, ams_printers = BambuService.build_ams_units_view(
        snapshots, pending_events, printer_names=printer_names
    )
    ams_queue_rows = BambuService.build_ams_queue_rows(
        snapshots, pending_events, printer_names=printer_names
    )

    return await _base_context(
        request,
        session,
        current_user,
        active_nav="inventory",
        bambu_ams_enabled=bambu_ams_enabled,
        bambu_cfg=bambu_cfg,
        bambu_ams_snapshot=snapshots[0] if snapshots else None,
        bambu_ams_snapshots=snapshots,
        ams_units=ams_units,
        ams_printers=ams_printers,
        printer_names=printer_names,
        ams_queue_rows=ams_queue_rows,
        ams_pending_events=pending_events,
        ams_filament_spools=await AmsSyncService.list_filament_spools(session),
        ams_storage_locations=await AmsSyncService.list_relocate_locations(session)
        if bambu_ams_enabled
        else [],
        ams_saved=saved,
        ams_error=error,
        is_htmx_oob=True,
    )


@router.post("/admin/integrations/bambu/sync")
async def sync_bambu_ams_now(
    request: Request,
    source: str = Query(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(
        require_any_permission("hardware:configure", "item:create", "stock:adjust")
    ),
) -> Response:
    try:
        snapshot = await BambuService.poll_printer_once(
            session,
            actor_user_id=current_user.id,
            force=True,
        )
    except (MqttTransportError, ValueError, RuntimeError) as exc:
        if _wants_html(request):
            if _wants_capture_ams_panel(request, source):
                ctx = await _capture_ams_context(request, session, current_user, error=f"Bambu AMS: {exc}")
                return templates.TemplateResponse(request, "partials/_ams_spool_panel.html", ctx)
            ctx = await _admin_context(
                request, session, current_user, tab="hardware", error=f"Bambu AMS: {exc}"
            )
            return templates.TemplateResponse(request, "partials/admin_tab_hardware.html", ctx)
        return JSONResponse(status_code=502, content={"ok": False, "detail": str(exc)})

    if _wants_html(request):
        if _wants_capture_ams_panel(request, source):
            ctx = await _capture_ams_context(request, session, current_user, saved="bambu_synced")
            return templates.TemplateResponse(request, "partials/_ams_spool_panel.html", ctx)
        ctx = await _admin_context(
            request, session, current_user, tab="hardware", saved="bambu_synced"
        )
        return templates.TemplateResponse(request, "partials/admin_tab_hardware.html", ctx)
    return JSONResponse(content={"ok": True, "ams": snapshot.to_dict()})


@router.get("/api/integrations/bambu/status")
async def get_bambu_ams_status_api(
    session: AsyncSession = Depends(get_session),
    _current_user: CurrentUserContext = Depends(require_permission("item:read")),
) -> JSONResponse:
    cfg = await SettingsService.get_effective_bambu_config(session)
    snapshot = await BambuService.get_last_ams_snapshot(session, include_when_disabled=True)
    return JSONResponse(
        content={
            "enabled": cfg.enabled,
            "configured": cfg.is_configured,
            "serial": cfg.serial,
            "ams": snapshot.to_dict() if snapshot else None,
        }
    )


@router.post("/api/integrations/bambu/event")
async def ingest_bambu_ams_event_api(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(
        require_any_permission("hardware:configure", "stock:adjust", "system:admin")
    ),
) -> JSONResponse:
    cfg = await SettingsService.get_effective_bambu_config(session)
    if not cfg.enabled:
        raise HTTPException(status_code=409, detail="Bambu Lab integration is disabled")
    try:
        payload = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=422, detail="Invalid JSON payload") from exc
    try:
        locale = getattr(request.state, "lang", None) or "en"
        snapshot = await BambuService.process_event(
            session,
            payload,
            actor_user_id=current_user.id,
            locale=locale,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return JSONResponse(content={"ok": True, "ams": snapshot.to_dict()})


@router.post("/admin/integrations/bambu/queue/{event_id}/create")
async def create_spool_from_ams_queue(
    event_id: int,
    request: Request,
    source: str = Query(default=""),
    initial_weight_g: float | None = Form(default=None),
    color_name: str | None = Form(default=None),
    vendor: str | None = Form(default=None),
    material_label: str | None = Form(default=None),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(
        require_any_permission("hardware:configure", "item:create", "stock:adjust")
    ),
) -> Response:
    from app.services.integrations.ams_sync_service import AmsSyncService

    entry = await session.get(AmsEventQueue, event_id)
    if entry is None:
        raise HTTPException(status_code=404, detail="AMS queue event not found")
    if not entry.rfid_uid and entry.event_type != "spool_removed":
        meta = entry.metadata_json or {}
        capture_url = BambuService.build_manual_capture_url(
            tray_info_idx=str(meta.get("tray_info_idx") or ""),
            material=entry.material or "",
            color_hex=entry.color_hex or "",
            printer_id=entry.last_printer_id or entry.printer_id or "default",
            slot_index=int(entry.last_slot_index or entry.slot_index or 1),
            ams_id=int(meta.get("ams_id", 0) or 0),
            queue_id=entry.id,
        )
        return _redirect_to_manual_capture(request, capture_url)

    try:
        item = await AmsSyncService.create_spool_from_event(
            session,
            event_id=event_id,
            user_id=current_user.id,
            initial_weight_g=max(0.0, float(initial_weight_g))
            if initial_weight_g is not None
            else None,
            color_name_override=color_name,
            vendor_override=vendor,
            material_label_override=material_label,
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if _wants_html(request):
        if _wants_capture_ams_panel(request, source):
            ctx = await _capture_ams_context(request, session, current_user, saved="bambu_synced")
            resp = templates.TemplateResponse(request, "partials/_ams_spool_panel.html", ctx)
            resp.headers["HX-Trigger"] = "beakerItemUpdated"
            return resp
        ctx = await _admin_context(request, session, current_user, tab="hardware", saved="bambu_synced")
        return templates.TemplateResponse(request, "partials/admin_tab_hardware.html", ctx)
    return JSONResponse(content={"ok": True, "item_id": item.id})


@router.post("/admin/integrations/bambu/queue/{event_id}/link")
async def link_spool_to_ams_queue(
    event_id: int,
    request: Request,
    source: str = Query(default=""),
    item_id: int = Form(...),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(
        require_any_permission("hardware:configure", "item:create", "stock:adjust")
    ),
) -> Response:
    from app.services.integrations.ams_sync_service import AmsSyncService

    entry = await session.get(AmsEventQueue, event_id)
    if entry is None:
        raise HTTPException(status_code=404, detail="AMS queue event not found")
    if not entry.rfid_uid and entry.event_type != "spool_removed":
        meta = entry.metadata_json or {}
        capture_url = BambuService.build_manual_capture_url(
            tray_info_idx=str(meta.get("tray_info_idx") or ""),
            material=entry.material or "",
            color_hex=entry.color_hex or "",
            printer_id=entry.last_printer_id or entry.printer_id or "default",
            slot_index=int(entry.last_slot_index or entry.slot_index or 1),
            ams_id=int(meta.get("ams_id", 0) or 0),
            queue_id=entry.id,
        )
        return _redirect_to_manual_capture(request, capture_url)

    try:
        item = await AmsSyncService.link_spool_to_event(
            session,
            event_id=event_id,
            item_id=item_id,
            user_id=current_user.id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if _wants_html(request):
        if _wants_capture_ams_panel(request, source):
            ctx = await _capture_ams_context(request, session, current_user, saved="bambu_synced")
            resp = templates.TemplateResponse(request, "partials/_ams_spool_panel.html", ctx)
            resp.headers["HX-Trigger"] = "beakerItemUpdated"
            return resp
        ctx = await _admin_context(request, session, current_user, tab="hardware", saved="bambu_synced")
        return templates.TemplateResponse(request, "partials/admin_tab_hardware.html", ctx)
    return JSONResponse(content={"ok": True, "item_id": item.id})


@router.post("/admin/integrations/bambu/queue/{event_id}/ignore")
async def ignore_ams_queue_event(
    event_id: int,
    request: Request,
    source: str = Query(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(
        require_any_permission("hardware:configure", "item:create", "stock:adjust")
    ),
) -> Response:
    from app.services.integrations.ams_sync_service import AmsSyncService

    entry = await session.get(AmsEventQueue, event_id)
    if entry is None:
        raise HTTPException(status_code=404, detail="AMS queue event not found")
    if not entry.rfid_uid and entry.event_type != "spool_removed":
        meta = entry.metadata_json or {}
        capture_url = BambuService.build_manual_capture_url(
            tray_info_idx=str(meta.get("tray_info_idx") or ""),
            material=entry.material or "",
            color_hex=entry.color_hex or "",
            printer_id=entry.last_printer_id or entry.printer_id or "default",
            slot_index=int(entry.last_slot_index or entry.slot_index or 1),
            ams_id=int(meta.get("ams_id", 0) or 0),
            queue_id=entry.id,
        )
        return _redirect_to_manual_capture(request, capture_url)

    try:
        await AmsSyncService.ignore_event(session, event_id=event_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if _wants_html(request):
        if _wants_capture_ams_panel(request, source):
            ctx = await _capture_ams_context(request, session, current_user, saved="bambu")
            return templates.TemplateResponse(request, "partials/_ams_spool_panel.html", ctx)
        ctx = await _admin_context(request, session, current_user, tab="hardware", saved="bambu")
        return templates.TemplateResponse(request, "partials/admin_tab_hardware.html", ctx)
    return JSONResponse(content={"ok": True})


@router.post("/admin/integrations/bambu/queue/{event_id}/relocate")
async def relocate_ams_queue_spool(
    event_id: int,
    request: Request,
    source: str = Query(default=""),
    storage_location_id: int = Form(...),
    save_as_default: bool = Form(default=False),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(
        require_any_permission("hardware:configure", "item:create", "stock:adjust")
    ),
) -> Response:
    from app.services.integrations.ams_sync_service import AmsSyncService

    try:
        item = await AmsSyncService.relocate_removed_spool(
            session,
            event_id=event_id,
            storage_location_id=storage_location_id,
            user_id=current_user.id,
            save_as_default=bool(save_as_default),
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if _wants_html(request):
        if _wants_capture_ams_panel(request, source):
            ctx = await _capture_ams_context(request, session, current_user, saved="bambu_synced")
            resp = templates.TemplateResponse(request, "partials/_ams_spool_panel.html", ctx)
            resp.headers["HX-Trigger"] = "beakerItemUpdated"
            return resp
        ctx = await _admin_context(request, session, current_user, tab="hardware", saved="bambu_synced")
        return templates.TemplateResponse(request, "partials/admin_tab_hardware.html", ctx)
    return JSONResponse(content={"ok": True, "item_id": item.id})


@router.post("/admin/integrations/bambu/slots/{slot_index}/link")
async def link_ams_slot_to_spool(
    slot_index: int,
    request: Request,
    source: str = Query(default=""),
    printer_id: str = Query(default=""),
    ams_id: int = Query(default=0),
    item_id: int = Form(...),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(
        require_any_permission("hardware:configure", "item:create", "stock:adjust")
    ),
) -> Response:
    from app.services.integrations.ams_sync_service import AmsSyncService

    if not 1 <= slot_index <= 4:
        raise HTTPException(status_code=422, detail="slot_index must be 1..4")
    cfg = await SettingsService.get_effective_bambu_config(session)
    snapshots = await BambuService.get_all_ams_snapshots(session, include_when_disabled=True)
    target_pid = (printer_id or "").strip()
    snapshot = (
        next((s for s in snapshots if (s.serial or "default") == target_pid), None)
        if target_pid
        else (snapshots[0] if snapshots else None)
    )
    resolved_pid = target_pid or (snapshot.serial if snapshot else "") or cfg.serial or "default"
    rfid_uid = ""
    if snapshot:
        slot_obj = next(
            (s for s in snapshot.slots if s.slot == slot_index and int(s.ams_id or 0) == ams_id),
            None,
        ) or next((s for s in snapshot.slots if s.slot == slot_index), None)
        if slot_obj:
            rfid_uid = slot_obj.rfid_uid
    try:
        item = await AmsSyncService.link_slot_to_item(
            session,
            printer_id=resolved_pid,
            slot_index=slot_index,
            item_id=item_id,
            user_id=current_user.id,
            rfid_uid=rfid_uid,
            ams_id=ams_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if _wants_html(request):
        if _wants_capture_ams_panel(request, source):
            ctx = await _capture_ams_context(request, session, current_user, saved="bambu_synced")
            resp = templates.TemplateResponse(request, "partials/_ams_spool_panel.html", ctx)
            resp.headers["HX-Trigger"] = "beakerItemUpdated"
            return resp
        ctx = await _admin_context(request, session, current_user, tab="hardware", saved="bambu_synced")
        return templates.TemplateResponse(request, "partials/admin_tab_hardware.html", ctx)
    return JSONResponse(content={"ok": True, "item_id": item.id})


@router.post("/admin/integrations/bambu/slots/{slot_index}/create")
async def create_spool_from_ams_slot(
    slot_index: int,
    request: Request,
    source: str = Query(default=""),
    printer_id: str = Query(default=""),
    ams_id: int = Query(default=0),
    initial_weight_g: float | None = Form(default=None),
    color_name: str | None = Form(default=None),
    vendor: str | None = Form(default=None),
    material_label: str | None = Form(default=None),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(
        require_any_permission("hardware:configure", "item:create", "stock:adjust")
    ),
) -> Response:
    from app.services.integrations.ams_sync_service import AmsSyncService

    if not 1 <= slot_index <= 4:
        raise HTTPException(status_code=422, detail="slot_index must be 1..4")
    cfg = await SettingsService.get_effective_bambu_config(session)
    snapshots = await BambuService.get_all_ams_snapshots(session, include_when_disabled=True)
    target_pid = (printer_id or "").strip()
    snapshot = (
        next((s for s in snapshots if (s.serial or "default") == target_pid), None)
        if target_pid
        else (snapshots[0] if snapshots else None)
    )
    resolved_pid = target_pid or (snapshot.serial if snapshot else "") or cfg.serial or "default"
    slot_obj = (
        next(
            (s for s in snapshot.slots if s.slot == slot_index and int(s.ams_id or 0) == ams_id),
            None,
        )
        or next((s for s in snapshot.slots if s.slot == slot_index), None)
        if snapshot
        else None
    )

    # Idempotency guard: prevent duplicate Item creation on double-click / race
    if slot_obj and slot_obj.matched_item_id:
        existing_item = await session.get(Item, slot_obj.matched_item_id)
        if existing_item is not None and existing_item.deleted_at is None:
            if _wants_html(request):
                if _wants_capture_ams_panel(request, source):
                    ctx = await _capture_ams_context(request, session, current_user, saved="bambu_synced")
                    resp = templates.TemplateResponse(request, "partials/_ams_spool_panel.html", ctx)
                    resp.headers["HX-Trigger"] = "beakerItemUpdated"
                    return resp
                ctx = await _admin_context(request, session, current_user, tab="hardware", saved="bambu_synced")
                return templates.TemplateResponse(request, "partials/admin_tab_hardware.html", ctx)
            return JSONResponse(content={"ok": True, "item_id": existing_item.id})

    pending = await AmsSyncService.list_pending_events(session)
    matching_evt = next(
        (
            e
            for e in pending
            if (
                ((e.last_printer_id or e.printer_id or "default") == resolved_pid or not target_pid)
                and (
                    (e.last_slot_index or e.slot_index) == slot_index
                    or (slot_obj and slot_obj.rfid_uid and e.rfid_uid == slot_obj.rfid_uid)
                )
            )
        ),
        None,
    )
    if slot_obj and not slot_obj.rfid_uid:
        capture_url = BambuService.build_manual_capture_url(
            tray_info_idx=slot_obj.tray_info_idx,
            material=slot_obj.material,
            color_hex=slot_obj.color_hex,
            printer_id=resolved_pid,
            slot_index=slot_index,
            ams_id=int(slot_obj.ams_id or ams_id),
            queue_id=matching_evt.id if (matching_evt and not matching_evt.rfid_uid) else None,
        )
        return _redirect_to_manual_capture(request, capture_url)
    if slot_obj is None and matching_evt is not None and not matching_evt.rfid_uid:
        meta = matching_evt.metadata_json or {}
        capture_url = BambuService.build_manual_capture_url(
            tray_info_idx=str(meta.get("tray_info_idx") or ""),
            material=matching_evt.material or "",
            color_hex=matching_evt.color_hex or "",
            printer_id=matching_evt.last_printer_id or matching_evt.printer_id or resolved_pid,
            slot_index=slot_index,
            ams_id=int(meta.get("ams_id", ams_id) or ams_id),
            queue_id=matching_evt.id,
        )
        return _redirect_to_manual_capture(request, capture_url)

    if matching_evt is not None and matching_evt.id is not None:
        item = await AmsSyncService.create_spool_from_event(
            session,
            event_id=matching_evt.id,
            user_id=current_user.id,
            initial_weight_g=max(0.0, float(initial_weight_g))
            if initial_weight_g is not None
            else None,
            color_name_override=color_name,
            vendor_override=vendor,
            material_label_override=material_label,
        )
    else:
        resolved_weight = (
            max(0.0, float(initial_weight_g))
            if initial_weight_g is not None
            else (
                float(slot_obj.estimated_remaining_g)
                if (slot_obj and slot_obj.estimated_remaining_g is not None)
                else 1000.0
            )
        )
        slot_meta = (
            slot_obj.to_metadata_dict()
            if (slot_obj and slot_obj.has_rfid)
            else {"ams_id": ams_id}
        )
        item = await AmsSyncService._create_filament_item_for_slot(
            session,
            printer_id=resolved_pid,
            slot_index=slot_index,
            rfid_uid=(slot_obj.rfid_uid or None) if slot_obj else None,
            material=(slot_obj.material or None) if slot_obj else None,
            material_label=(material_label or "").strip()
            or ((slot_obj.material_label or None) if slot_obj else None),
            color_hex=(slot_obj.color_hex or None) if slot_obj else None,
            color_name=(color_name or "").strip()
            or ((slot_obj.color_name or None) if slot_obj else None),
            vendor=(vendor or "").strip() or ((slot_obj.vendor or None) if slot_obj else None),
            initial_weight_g=resolved_weight,
            consumed_g=0.0,
            user_id=current_user.id,
            auto_created=False,
            metadata=slot_meta,
        )
        await AmsSyncService.set_slot_mapping(
            session,
            printer_id=resolved_pid,
            slot_index=slot_index,
            item_id=int(item.id),  # type: ignore[arg-type]
            ams_id=int(ams_id or 0),
            signature=AmsSyncService.build_slot_signature(
                rfid_uid=slot_obj.rfid_uid if slot_obj else None,
                material=slot_obj.material if slot_obj else None,
                color_hex=slot_obj.color_hex if slot_obj else None,
                vendor=(vendor or "").strip() or (slot_obj.vendor if slot_obj else None),
            ),
            user_id=current_user.id,
        )
        await BambuService.mark_slot_matched_in_snapshot(
            session,
            slot_index=slot_index,
            item=item,
            rfid_uid=(slot_obj.rfid_uid or None) if slot_obj else None,
            printer_id=resolved_pid,
            ams_id=ams_id,
            actor_user_id=current_user.id,
        )
        await session.commit()

    if _wants_html(request):
        if _wants_capture_ams_panel(request, source):
            ctx = await _capture_ams_context(request, session, current_user, saved="bambu_synced")
            resp = templates.TemplateResponse(request, "partials/_ams_spool_panel.html", ctx)
            resp.headers["HX-Trigger"] = "beakerItemUpdated"
            return resp
        ctx = await _admin_context(request, session, current_user, tab="hardware", saved="bambu_synced")
        return templates.TemplateResponse(request, "partials/admin_tab_hardware.html", ctx)
    return JSONResponse(content={"ok": True, "item_id": item.id})


@router.post("/admin/settings/home-assistant")
async def save_home_assistant_settings(
    request: Request,
    enabled: str = Form(default=""),
    mqtt_host: str = Form(default=""),
    mqtt_port: int = Form(default=1883),
    mqtt_username: str = Form(default=""),
    mqtt_password: str = Form(default=""),
    clear_mqtt_password: str = Form(default=""),
    topic_prefix: str = Form(default="beaker"),
    discovery_prefix: str = Form(default="homeassistant"),
    webhook_url: str = Form(default=""),
    webhook_secret: str = Form(default=""),
    clear_webhook_secret: str = Form(default=""),
    notify_low_stock: str = Form(default=""),
    notify_pick_by_light: str = Form(default=""),
    flags_present: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("hardware:configure")),
) -> Response:
    await SettingsService.save_ha_settings(
        session,
        enabled=_as_bool(enabled),
        mqtt_host=mqtt_host,
        mqtt_port=mqtt_port,
        mqtt_username=mqtt_username,
        mqtt_password=mqtt_password if mqtt_password else None,
        clear_mqtt_password=_as_bool(clear_mqtt_password),
        topic_prefix=topic_prefix,
        discovery_prefix=discovery_prefix,
        webhook_url=webhook_url,
        webhook_secret=webhook_secret if webhook_secret else None,
        clear_webhook_secret=_as_bool(clear_webhook_secret),
        notify_low_stock=_as_bool(notify_low_stock) if flags_present else True,
        notify_pick_by_light=_as_bool(notify_pick_by_light) if flags_present else True,
        user_id=current_user.id,
    )
    if _wants_html(request):
        ctx = await _admin_context(request, session, current_user, tab="hardware", saved="ha")
        return templates.TemplateResponse(request, "partials/admin_tab_hardware.html", ctx)
    return RedirectResponse(url="/admin?tab=hardware&saved=ha", status_code=303)


@router.post("/admin/integrations/home-assistant/test")
async def test_home_assistant_integration(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("hardware:configure")),
) -> Response:
    disc_res = await HomeAssistantService.publish_discovery(session, force=True)
    evt_res = await HomeAssistantService.emit_event_with_session(
        session,
        "test",
        {"message": "BEAKER Home Assistant connectivity check", "actor": current_user.username},
        force=True,
    )
    ok = bool(disc_res.ok or evt_res.ok)
    if not _wants_html(request):
        return JSONResponse(
            status_code=200 if ok else 502,
            content={"ok": ok, "discovery": disc_res.to_dict(), "event": evt_res.to_dict()},
        )
    if ok:
        ctx = await _admin_context(
            request, session, current_user, tab="hardware", saved="ha_tested"
        )
    else:
        ctx = await _admin_context(
            request,
            session,
            current_user,
            tab="hardware",
            error=f"Home Assistant: {evt_res.detail or disc_res.detail}",
        )
    return templates.TemplateResponse(request, "partials/admin_tab_hardware.html", ctx)
