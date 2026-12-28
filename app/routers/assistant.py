"""Beaker Workshop Assistant JSON & Admin Configuration Routes (Module J — Issue #36)."""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_session
from app.routers.views import _admin_context, _resolve_view_locale, templates
from app.services import (
    CurrentUserContext,
    MCP_PERMISSION_CHOICES,
    McpClientService,
    SettingsService,
    WikiIndexService,
    get_current_user,
    get_i18n_service,
    render_icon,
    require_any_permission,
    require_permission,
)
from app.services.assistant_service import (
    AssistantActionConflictError,
    AssistantActionError,
    AssistantLlmUnreachableError,
    AssistantPermissionError,
    AssistantService,
)

router = APIRouter(tags=["assistant"])


class AssistantChatRequest(BaseModel):
    message: str = Field(default="", max_length=4000)
    history: list[dict[str, str]] = Field(default_factory=list)
    context: dict[str, Any] | None = None
    attachments: list[dict[str, Any]] = Field(default_factory=list)
    locale: str | None = None
    thread_id: int | None = None
    web_search: bool | None = None


class AssistantThreadCreateRequest(BaseModel):
    title: str | None = Field(default=None, max_length=120)
    locale: str | None = None


class AssistantConfirmRequest(BaseModel):
    confirm_token: str = Field(..., min_length=10, max_length=8192)
    locale: str | None = None


def _ensure_assistant_read_access(current_user: CurrentUserContext) -> None:
    if not current_user.has_any_permission("item:read", "wiki:read"):
        raise HTTPException(
            status_code=403,
            detail="Missing required permission: item:read or wiki:read",
        )


@router.get("/api/assistant/threads")
async def assistant_threads_list_api(
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> JSONResponse:
    _ensure_assistant_read_access(current_user)
    threads = await AssistantService.list_threads(session, current_user)
    return JSONResponse(content={"ok": True, "threads": threads})


@router.post("/api/assistant/threads")
async def assistant_threads_create_api(
    request: Request,
    body: AssistantThreadCreateRequest | None = None,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> JSONResponse:
    _ensure_assistant_read_access(current_user)
    locale = (body.locale if body else None) or await _resolve_view_locale(request, session, current_user)
    thread = await AssistantService.create_thread(
        session,
        current_user,
        title=body.title if body else None,
        locale=locale,
    )
    return JSONResponse(content={"ok": True, "thread": thread})


@router.delete("/api/assistant/threads/{thread_id}")
async def assistant_threads_delete_api(
    thread_id: int,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> JSONResponse:
    _ensure_assistant_read_access(current_user)
    deleted = await AssistantService.delete_thread(session, current_user, thread_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Thread not found")
    return JSONResponse(content={"ok": True, "deleted": True})


@router.get("/api/assistant/history")
async def assistant_history_get_api(
    thread_id: int | None = None,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> JSONResponse:
    _ensure_assistant_read_access(current_user)
    messages = await AssistantService.list_history(session, current_user, thread_id=thread_id)
    return JSONResponse(content={"ok": True, "messages": messages, "thread_id": thread_id})


@router.delete("/api/assistant/history")
async def assistant_history_clear_api(
    thread_id: int | None = None,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> JSONResponse:
    _ensure_assistant_read_access(current_user)
    deleted = await AssistantService.clear_history(session, current_user, thread_id=thread_id)
    return JSONResponse(content={"ok": True, "deleted": deleted})


@router.post("/api/assistant/upload")
async def assistant_upload_api(
    file: UploadFile = File(...),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> JSONResponse:
    _ensure_assistant_read_access(current_user)
    raw_bytes = await file.read()
    try:
        attachment = await AssistantService.process_uploaded_file(
            filename=file.filename or "attachment",
            content_type=file.content_type or "",
            data=raw_bytes,
        )
    except AssistantActionError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return JSONResponse(content={"ok": True, "attachment": attachment})


@router.post("/api/assistant/chat")
async def assistant_chat_api(
    body: AssistantChatRequest,
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> JSONResponse:
    _ensure_assistant_read_access(current_user)
    locale = body.locale or await _resolve_view_locale(request, session, current_user)
    try:
        outcome = await AssistantService.chat(
            session,
            current_user,
            message=body.message,
            history=body.history,
            context=body.context,
            attachments=body.attachments,
            locale=locale,
            thread_id=body.thread_id,
            web_search=body.web_search,
        )
    except AssistantActionError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except AssistantLlmUnreachableError as exc:
        hx_trigger = json.dumps(
            {
                "beaker:system-error": {
                    "code": exc.code,
                    "message": exc.message,
                    "status": exc.status_code,
                }
            }
        )
        clean_detail = (exc.detail or exc.message).replace("\r", " ").replace("\n", " ").strip()
        err_payload: dict[str, Any] = {
            "ok": False,
            "error": True,
            "error_type": "system_error",
            "code": exc.code,
            "message": exc.message,
            "detail": clean_detail,
            "status": "error",
        }
        if exc.debug_info:
            err_payload["debug_info"] = exc.debug_info
        return JSONResponse(
            status_code=exc.status_code,
            content=err_payload,
            headers={
                "HX-Trigger": hx_trigger,
                "X-Error-Detail": clean_detail[:512],
            },
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return JSONResponse(content={"ok": True, **outcome.to_dict()})


@router.post("/api/assistant/confirm")
async def assistant_confirm_action_api(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> JSONResponse:
    ctype = (request.headers.get("content-type") or "").lower()
    req_locale: str | None = None
    if "application/json" in ctype:
        raw = await request.json()
        parsed = AssistantConfirmRequest.model_validate(raw)
        token = parsed.confirm_token
        req_locale = parsed.locale
    else:
        form = await request.form()
        token = str(form.get("confirm_token") or "").strip()
        if not token:
            raise HTTPException(status_code=422, detail="confirm_token is required")

    locale = req_locale or await _resolve_view_locale(request, session, current_user)
    try:
        result = await AssistantService.confirm_and_execute_action(
            session, current_user, token, locale=locale
        )
    except AssistantPermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except AssistantActionConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except AssistantActionError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return JSONResponse(content=result)


@router.post("/api/assistant/cancel")
async def assistant_cancel_action_api(
    body: AssistantConfirmRequest,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> JSONResponse:
    _ensure_assistant_read_access(current_user)
    try:
        result = await AssistantService.cancel_action(
            session, current_user, body.confirm_token
        )
    except AssistantPermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except AssistantActionConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except AssistantActionError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return JSONResponse(content=result)


@router.post("/api/assistant/reindex")
async def assistant_reindex_knowledge_api(
    session: AsyncSession = Depends(get_session),
    _current_user: CurrentUserContext = Depends(
        require_any_permission("wiki:write", "system:admin")
    ),
) -> JSONResponse:
    stats = await WikiIndexService.sync_all(session, force=True)
    return JSONResponse(content={"ok": True, "stats": stats})


@router.post("/admin/settings/assistant")
async def save_admin_assistant_settings(
    request: Request,
    web_search_enabled: str = Form(default=""),
    searxng_url: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> Response:
    is_on = (web_search_enabled or "").strip().lower() in ("1", "true", "on", "yes")
    await SettingsService.save_assistant_settings(
        session,
        web_search_enabled=is_on,
        searxng_url=searxng_url,
        user_id=current_user.id,
    )
    if request.headers.get("HX-Request") == "true":
        ctx = await _admin_context(request, session, current_user, tab="llm", saved="assistant")
        return templates.TemplateResponse(request, "partials/admin_tab_llm.html", ctx)
    return RedirectResponse(url="/admin?tab=llm&saved=assistant", status_code=303)


# -------------------------------------------------------- MCP Server Admin Routes


def _wants_json(request: Request) -> bool:
    accept = (request.headers.get("accept") or "").lower()
    ctype = (request.headers.get("content-type") or "").lower()
    return (
        "application/json" in accept
        or ("application/json" in ctype and request.headers.get("hx-request") != "true")
    )


def _parse_bool_flag(val: Any, *, default: bool = False) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    return str(val).strip().lower() in ("1", "true", "on", "yes")


def _parse_headers_payload(raw_headers: Any, form: Any = None) -> dict[str, str]:
    if isinstance(raw_headers, dict):
        return {
            str(k).strip(): str(v).strip()
            for k, v in raw_headers.items()
            if str(k).strip()
        }
    if isinstance(raw_headers, str) and raw_headers.strip():
        try:
            parsed = json.loads(raw_headers)
            if isinstance(parsed, dict):
                return {
                    str(k).strip(): str(v).strip()
                    for k, v in parsed.items()
                    if str(k).strip()
                }
        except Exception:
            pass
    if form is not None:
        keys = form.getlist("header_key") if hasattr(form, "getlist") else []
        vals = form.getlist("header_value") if hasattr(form, "getlist") else []
        out: dict[str, str] = {}
        for k, v in zip(keys, vals):
            ck = str(k or "").strip()
            cv = str(v or "").strip()
            if ck and cv:
                out[ck] = cv
        return out
    return {}


async def _render_mcp_partial(
    request: Request,
    session: AsyncSession,
    current_user: CurrentUserContext,
    *,
    mcp_saved: str = "",
    mcp_error: str = "",
    mcp_test_result: dict[str, Any] | None = None,
    status_code: int = 200,
) -> Response:
    servers = [
        McpClientService.serialize_server(s, mask_secrets=True)
        for s in await McpClientService.list_servers(session)
    ]
    locale = await _resolve_view_locale(request, session, current_user)
    i18n = get_i18n_service()
    ctx = {
        "request": request,
        "mcp_servers": servers,
        "mcp_permission_choices": list(MCP_PERMISSION_CHOICES),
        "mcp_saved": mcp_saved,
        "mcp_error": mcp_error,
        "mcp_test_result": mcp_test_result,
        "locale": locale,
        "icon": render_icon,
        "t": i18n.make_translator(locale),
    }
    return templates.TemplateResponse(
        request,
        "partials/admin_mcp_servers.html",
        ctx,
        status_code=status_code,
    )


async def _extract_mcp_payload(request: Request) -> dict[str, Any]:
    ctype = (request.headers.get("content-type") or "").lower()
    if "application/json" in ctype:
        raw = await request.json()
        if not isinstance(raw, dict):
            raise HTTPException(status_code=422, detail="JSON object expected")
        return {
            "name": str(raw.get("name") or ""),
            "slug": raw.get("slug"),
            "transport": str(raw.get("transport") or "streamable_http"),
            "url": str(raw.get("url") or ""),
            "enabled": _parse_bool_flag(raw.get("enabled"), default=True),
            "verify_ssl": _parse_bool_flag(raw.get("verify_ssl"), default=True),
            "require_confirmation": _parse_bool_flag(
                raw.get("require_confirmation"), default=True
            ),
            "min_permission": str(raw.get("min_permission") or "item:read"),
            "headers_json": _parse_headers_payload(raw.get("headers_json")),
        }

    form = await request.form()
    has_headers_field = (
        "headers_json" in form
        or (hasattr(form, "getlist") and bool(form.getlist("header_key")))
    )
    return {
        "name": str(form.get("name") or ""),
        "slug": str(form.get("slug") or "") or None,
        "transport": str(form.get("transport") or "streamable_http"),
        "url": str(form.get("url") or ""),
        "enabled": _parse_bool_flag(form.get("enabled"), default=False)
        if "enabled" in form or "enabled_present" in form
        else True,
        "verify_ssl": _parse_bool_flag(form.get("verify_ssl"), default=False)
        if "verify_ssl" in form or "verify_ssl_present" in form
        else True,
        "require_confirmation": _parse_bool_flag(
            form.get("require_confirmation"), default=False
        )
        if "require_confirmation" in form or "require_confirmation_present" in form
        else True,
        "min_permission": str(form.get("min_permission") or "item:read"),
        "headers_json": (
            _parse_headers_payload(form.get("headers_json"), form)
            if has_headers_field
            else {}
        ),
    }


@router.get("/admin/mcp-servers")
async def list_mcp_servers_admin(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> Response:
    if _wants_json(request):
        servers = [
            McpClientService.serialize_server(s, mask_secrets=True)
            for s in await McpClientService.list_servers(session)
        ]
        return JSONResponse(content={"ok": True, "servers": servers})
    return await _render_mcp_partial(request, session, current_user)


@router.post("/admin/mcp-servers")
async def create_mcp_server_admin(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> Response:
    payload = await _extract_mcp_payload(request)
    try:
        server = await McpClientService.create_server(session, **payload)
    except ValueError as exc:
        if _wants_json(request):
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return await _render_mcp_partial(
            request, session, current_user, mcp_error=str(exc), status_code=422
        )
    if _wants_json(request):
        return JSONResponse(
            content={
                "ok": True,
                "server": McpClientService.serialize_server(server, mask_secrets=True),
            },
            status_code=201,
        )
    return await _render_mcp_partial(request, session, current_user, mcp_saved="created")


@router.post("/admin/mcp-servers/{server_id}")
@router.put("/admin/mcp-servers/{server_id}")
async def update_mcp_server_admin(
    server_id: int,
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> Response:
    payload = await _extract_mcp_payload(request)
    try:
        server = await McpClientService.update_server(session, server_id, **payload)
    except ValueError as exc:
        code = 404 if "not found" in str(exc).lower() else 422
        if _wants_json(request):
            raise HTTPException(status_code=code, detail=str(exc)) from exc
        return await _render_mcp_partial(
            request, session, current_user, mcp_error=str(exc), status_code=code
        )
    if _wants_json(request):
        return JSONResponse(
            content={
                "ok": True,
                "server": McpClientService.serialize_server(server, mask_secrets=True),
            }
        )
    return await _render_mcp_partial(request, session, current_user, mcp_saved="updated")


@router.post("/admin/mcp-servers/{server_id}/toggle")
async def toggle_mcp_server_admin(
    server_id: int,
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> Response:
    try:
        server = await McpClientService.toggle_server(session, server_id)
    except ValueError as exc:
        if _wants_json(request):
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return await _render_mcp_partial(
            request, session, current_user, mcp_error=str(exc), status_code=404
        )
    if _wants_json(request):
        return JSONResponse(
            content={
                "ok": True,
                "server": McpClientService.serialize_server(server, mask_secrets=True),
            }
        )
    return await _render_mcp_partial(request, session, current_user, mcp_saved="toggled")


@router.post("/admin/mcp-servers/{server_id}/test")
async def test_mcp_server_admin(
    server_id: int,
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> Response:
    server = await McpClientService.get_server(session, server_id)
    if server is None:
        if _wants_json(request):
            raise HTTPException(status_code=404, detail="MCP server not found")
        return await _render_mcp_partial(
            request, session, current_user, mcp_error="MCP server not found", status_code=404
        )
    outcome = await McpClientService.test_and_discover(session, server)
    if _wants_json(request):
        return JSONResponse(
            content={
                **outcome,
                "server": McpClientService.serialize_server(server, mask_secrets=True),
            }
        )
    return await _render_mcp_partial(
        request,
        session,
        current_user,
        mcp_test_result={"server_name": server.name, **outcome},
    )


@router.delete("/admin/mcp-servers/{server_id}")
@router.post("/admin/mcp-servers/{server_id}/delete")
async def delete_mcp_server_admin(
    server_id: int,
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> Response:
    deleted = await McpClientService.delete_server(session, server_id)
    if not deleted:
        if _wants_json(request):
            raise HTTPException(status_code=404, detail="MCP server not found")
        return await _render_mcp_partial(
            request, session, current_user, mcp_error="MCP server not found", status_code=404
        )
    if _wants_json(request):
        return JSONResponse(content={"ok": True, "deleted": True})
    return await _render_mcp_partial(request, session, current_user, mcp_saved="deleted")
