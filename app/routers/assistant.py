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
    SettingsService,
    WikiIndexService,
    get_current_user,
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


class AssistantConfirmRequest(BaseModel):
    confirm_token: str = Field(..., min_length=10, max_length=8192)


def _ensure_assistant_read_access(current_user: CurrentUserContext) -> None:
    if not current_user.has_any_permission("item:read", "wiki:read"):
        raise HTTPException(
            status_code=403,
            detail="Missing required permission: item:read or wiki:read",
        )


@router.get("/api/assistant/history")
async def assistant_history_get_api(
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> JSONResponse:
    _ensure_assistant_read_access(current_user)
    messages = await AssistantService.list_history(session, current_user)
    return JSONResponse(content={"ok": True, "messages": messages})


@router.delete("/api/assistant/history")
async def assistant_history_clear_api(
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> JSONResponse:
    _ensure_assistant_read_access(current_user)
    deleted = await AssistantService.clear_history(session, current_user)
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
        )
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
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "ok": False,
                "error": True,
                "error_type": "system_error",
                "code": exc.code,
                "message": exc.message,
                "detail": clean_detail,
                "status": "error",
            },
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
    if "application/json" in ctype:
        raw = await request.json()
        parsed = AssistantConfirmRequest.model_validate(raw)
        token = parsed.confirm_token
    else:
        form = await request.form()
        token = str(form.get("confirm_token") or "").strip()
        if not token:
            raise HTTPException(status_code=422, detail="confirm_token is required")

    try:
        result = await AssistantService.confirm_and_execute_action(
            session, current_user, token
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
