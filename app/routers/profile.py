"""Personal User Profile & Settings views (/profile), HTMX mutations, and secure /avatars/{user_id} delivery."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import get_session
from app.models import User
from app.routers.views import _base_context, _resolve_view_locale, templates
from app.services import (
    AuthError,
    AuthService,
    AvatarService,
    AvatarValidationError,
    CurrentUserContext,
    MAX_AVATAR_BYTES,
    SESSION_COOKIE_NAME,
    SettingsService,
    get_current_user,
    get_i18n_service,
    get_theme_loader_service,
)
from app.services.i18n_service import LOCALE_COOKIE_NAME

router = APIRouter(tags=["profile"])

VALID_PROFILE_TABS: tuple[str, ...] = ("profile", "preferences", "security")


def _normalize_profile_tab(raw: str | None) -> str:
    clean = (raw or "").strip().lower()
    return clean if clean in VALID_PROFILE_TABS else "profile"


def _ensure_profile_access(
    request: Request,
    current_user: CurrentUserContext,
) -> Response | None:
    """Redirect unauthenticated / guest users to /login?next=/profile (or / when AUTH_MODE=disabled)."""
    settings = get_settings()
    is_htmx = request.headers.get("HX-Request") == "true"

    if settings.auth_mode == "disabled":
        if is_htmx:
            return Response(status_code=204, headers={"HX-Redirect": "/"})
        return RedirectResponse(url="/", status_code=303)

    if (
        not current_user.is_authenticated
        or current_user.username == "guest"
        or (current_user.user.id or 0) <= 0
    ):
        login_url = "/login?next=/profile"
        if is_htmx:
            return Response(status_code=401, headers={"HX-Redirect": login_url})
        return RedirectResponse(url=login_url, status_code=303)

    return None


def _translate_profile_error(error_code: str, locale: str, fallback: str = "") -> str:
    code = (error_code or "").strip()
    if not code:
        return ""
    i18n = get_i18n_service()
    key = f"profile.error_{code}"
    translated = i18n.translate(key, locale=locale)
    if translated != key:
        return translated
    return fallback or code


def _translate_profile_saved(saved_code: str, locale: str) -> str:
    code = (saved_code or "").strip()
    if not code:
        return ""
    i18n = get_i18n_service()
    key = f"profile.saved_{code}"
    translated = i18n.translate(key, locale=locale)
    return translated if translated != key else code


async def _load_authenticated_db_user(
    session: AsyncSession,
    current_user: CurrentUserContext,
) -> User:
    db_user = await session.get(User, current_user.id)
    if db_user is None or not db_user.is_active:
        raise HTTPException(status_code=404, detail="Authenticated user record not found")
    return db_user


async def _profile_context(
    request: Request,
    session: AsyncSession,
    current_user: CurrentUserContext,
    *,
    db_user: User | None = None,
    active_tab: str = "profile",
    saved: str = "",
    error_code: str = "",
    error_fallback: str = "",
    identity_saved: str = "",
    identity_error: str = "",
    preferences_saved: str = "",
    preferences_error: str = "",
    password_saved: str = "",
    password_error: str = "",
    pin_saved: str = "",
    pin_error: str = "",
    rfid_saved: str = "",
    rfid_error: str = "",
    mfa_saved: str = "",
    mfa_error: str = "",
    mfa_setup_secret: str = "",
    mfa_setup_token: str = "",
    mfa_qr_uri: str = "",
    mfa_recovery_codes: list[str] | None = None,
    form_display_name: str | None = None,
    form_bio: str | None = None,
    applied_theme_js: str | None = None,
) -> dict[str, Any]:
    user_obj = db_user or current_user.user
    current_user.user = user_obj
    locale = await _resolve_view_locale(request, session, current_user)

    if saved:
        msg = _translate_profile_saved(saved, locale)
        if active_tab == "preferences" and not preferences_saved:
            preferences_saved = msg
        elif active_tab == "security":
            if saved.startswith("rfid") and not rfid_saved:
                rfid_saved = msg
            elif saved.startswith("pin") and not pin_saved:
                pin_saved = msg
            elif not password_saved:
                password_saved = msg
        elif not identity_saved:
            identity_saved = msg

    if error_code:
        err_text = _translate_profile_error(error_code, locale, fallback=error_fallback)
        if active_tab == "preferences" and not preferences_error:
            preferences_error = err_text
        elif active_tab == "security":
            if error_code.startswith("rfid"):
                rfid_error = rfid_error or err_text
            elif error_code.startswith("pin") or error_code == "invalid_pin_format":
                pin_error = pin_error or err_text
            else:
                password_error = password_error or err_text
        elif not identity_error:
            identity_error = err_text

    return await _base_context(
        request,
        session,
        current_user,
        active_nav="profile",
        profile_user=user_obj,
        active_profile_tab=_normalize_profile_tab(active_tab),
        presets=AvatarService.list_presets(),
        color_swatches=AvatarService.list_color_swatches(),
        identity_saved=identity_saved,
        identity_error=identity_error,
        preferences_saved=preferences_saved,
        preferences_error=preferences_error,
        password_saved=password_saved,
        password_error=password_error,
        pin_saved=pin_saved,
        pin_error=pin_error,
        rfid_saved=rfid_saved,
        rfid_error=rfid_error,
        mfa_saved=mfa_saved,
        mfa_error=mfa_error,
        mfa_setup_secret=mfa_setup_secret,
        mfa_setup_token=mfa_setup_token,
        mfa_qr_uri=mfa_qr_uri,
        mfa_recovery_codes=mfa_recovery_codes or [],
        can_manage_rfid=current_user.has_any_permission("user:manage", "system:admin"),
        form_display_name=form_display_name if form_display_name is not None else (user_obj.display_name or user_obj.username),
        form_bio=form_bio if form_bio is not None else (user_obj.bio or ""),
        applied_theme_js=applied_theme_js,
    )


def _render_identity_htmx_with_oob(ctx: dict[str, Any]) -> HTMLResponse:
    """Render identity card partial plus out-of-band updates for sidebar card and top-header avatar."""
    card_html = templates.env.get_template("partials/profile_identity_card.html").render(ctx)
    oob_html = templates.env.get_template("partials/profile_oob_identity.html").render(ctx)
    return HTMLResponse(f"{card_html}\n{oob_html}")


@router.get("/avatars/{user_id}")
async def serve_user_avatar(
    user_id: int,
    v: str = Query(default=""),
    session: AsyncSession = Depends(get_session),
    _current_user: CurrentUserContext = Depends(get_current_user),
) -> Response:
    if user_id <= 0:
        raise HTTPException(status_code=404, detail="Avatar not found")
    user = await session.get(User, user_id)
    if (
        user is None
        or not user.is_active
        or not AvatarService.is_file_avatar_type(user.avatar_type)
        or not user.avatar_value
    ):
        raise HTTPException(status_code=404, detail="Avatar not found")

    resolved = AvatarService.resolve_avatar_file(user.avatar_value)
    if resolved is None:
        raise HTTPException(status_code=404, detail="Avatar file not found")

    file_path, media_type = resolved
    cache_ctrl = "public, max-age=86400" if v else "no-cache"
    headers = {
        "Cache-Control": cache_ctrl,
        "X-Content-Type-Options": "nosniff",
    }
    if media_type == "image/svg+xml":
        headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'; sandbox"
    return FileResponse(
        path=str(file_path),
        media_type=media_type,
        headers=headers,
    )


@router.get("/profile", response_class=HTMLResponse)
async def profile_view(
    request: Request,
    tab: str = Query(default="profile"),
    saved: str = Query(default=""),
    error: str = Query(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> Response:
    guard = _ensure_profile_access(request, current_user)
    if guard is not None:
        return guard

    db_user = await _load_authenticated_db_user(session, current_user)
    ctx = await _profile_context(
        request,
        session,
        current_user,
        db_user=db_user,
        active_tab=_normalize_profile_tab(tab),
        saved=saved,
        error_code=error,
    )
    return templates.TemplateResponse(request, "profile.html", ctx)


@router.post("/profile/identity", response_class=HTMLResponse)
async def update_profile_identity(
    request: Request,
    display_name: str = Form(default=""),
    bio: str = Form(default=""),
    avatar_preset: str = Form(default=""),
    avatar_color: str | None = Form(default=None),
    reset_avatar: str = Form(default=""),
    avatar_file: UploadFile | None = File(default=None),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> Response:
    guard = _ensure_profile_access(request, current_user)
    if guard is not None:
        return guard

    is_htmx = request.headers.get("HX-Request") == "true"
    db_user = await _load_authenticated_db_user(session, current_user)
    locale = await _resolve_view_locale(request, session, current_user)

    clean_display = (display_name or "").strip()
    raw_bio = (bio or "").replace("\r\n", "\n").strip()

    error_code = ""
    error_fallback = ""
    if not clean_display:
        error_code = "empty_display_name"
    elif len(clean_display) > 120:
        error_code = "display_name_too_long"
    elif len(raw_bio) > 500:
        error_code = "bio_too_long"

    if not error_code and avatar_color is not None:
        try:
            db_user.avatar_color = AvatarService.validate_avatar_color(avatar_color)
        except AvatarValidationError as exc:
            error_code = f"avatar_{exc.code}"
            error_fallback = str(exc)

    if not error_code:
        prev_upload = (
            db_user.avatar_value
            if AvatarService.is_file_avatar_type(db_user.avatar_type)
            else None
        )
        if avatar_file is not None and (avatar_file.filename or "").strip():
            raw_bytes = await avatar_file.read(MAX_AVATAR_BYTES + 1)
            try:
                new_type, new_filename = AvatarService.save_uploaded_file(
                    int(db_user.id or current_user.id),
                    raw_bytes,
                    filename_hint=(avatar_file.filename or "").strip(),
                    content_type=(avatar_file.content_type or ""),
                    previous_filename=prev_upload,
                )
                db_user.avatar_type = new_type
                db_user.avatar_value = new_filename
            except AvatarValidationError as exc:
                error_code = f"avatar_{exc.code}"
                error_fallback = str(exc)
        elif reset_avatar.strip().lower() in ("1", "true", "yes", "on"):
            if prev_upload:
                AvatarService.delete_avatar_file(prev_upload)
            db_user.avatar_type = "initials"
            db_user.avatar_value = None
        elif avatar_preset.strip():
            try:
                valid_preset = AvatarService.validate_preset_id(avatar_preset)
                if prev_upload:
                    AvatarService.delete_avatar_file(prev_upload)
                db_user.avatar_type = "preset"
                db_user.avatar_value = valid_preset
            except AvatarValidationError as exc:
                error_code = f"avatar_{exc.code}"
                error_fallback = str(exc)

    if error_code:
        err_msg = _translate_profile_error(error_code, locale, fallback=error_fallback)
        ctx = await _profile_context(
            request,
            session,
            current_user,
            db_user=db_user,
            active_tab="profile",
            identity_error=err_msg,
            form_display_name=display_name,
            form_bio=bio,
        )
        if is_htmx:
            return templates.TemplateResponse(request, "partials/profile_identity_card.html", ctx)
        return templates.TemplateResponse(request, "profile.html", ctx, status_code=400)

    db_user.display_name = clean_display
    db_user.bio = raw_bio or None
    await session.commit()
    await session.refresh(db_user)

    if is_htmx:
        ctx = await _profile_context(
            request,
            session,
            current_user,
            db_user=db_user,
            active_tab="profile",
            identity_saved=_translate_profile_saved("identity_updated", locale),
        )
        return _render_identity_htmx_with_oob(ctx)

    return RedirectResponse(url="/profile?tab=profile&saved=identity_updated", status_code=303)


_ALLOWED_AVATAR_MIMES: frozenset[str] = frozenset(
    {
        "image/png",
        "image/jpeg",
        "image/jpg",
        "image/pjpeg",
        "image/webp",
        "image/svg+xml",
    }
)
_XML_SVG_FALLBACK_MIMES: frozenset[str] = frozenset(
    {"text/xml", "application/xml", "text/plain"}
)
_GENERIC_BINARY_MIMES: frozenset[str] = frozenset(
    {"application/octet-stream", "binary/octet-stream"}
)
_ALLOWED_AVATAR_EXTS: frozenset[str] = frozenset(
    {".png", ".jpg", ".jpeg", ".webp", ".svg"}
)


@router.post("/profile/avatar/upload", response_class=HTMLResponse)
async def upload_profile_avatar(
    request: Request,
    avatar_file: UploadFile | None = File(default=None),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> Response:
    guard = _ensure_profile_access(request, current_user)
    if guard is not None:
        return guard

    is_htmx = request.headers.get("HX-Request") == "true"
    db_user = await _load_authenticated_db_user(session, current_user)
    locale = await _resolve_view_locale(request, session, current_user)

    raw_filename = (avatar_file.filename if avatar_file is not None else "") or ""
    clean_filename = raw_filename.strip()
    if avatar_file is None or not clean_filename:
        err_msg = _translate_profile_error("avatar_empty", locale)
        ctx = await _profile_context(
            request,
            session,
            current_user,
            db_user=db_user,
            active_tab="profile",
            identity_error=err_msg,
        )
        if is_htmx:
            return templates.TemplateResponse(request, "partials/profile_identity_card.html", ctx)
        return templates.TemplateResponse(request, "profile.html", ctx, status_code=400)

    content_type = (avatar_file.content_type or "").split(";")[0].strip().lower()
    dot_idx = clean_filename.rfind(".")
    ext = clean_filename[dot_idx:].lower() if dot_idx >= 0 else ""
    svg_xml_mime_ok = ext == ".svg" and content_type in _XML_SVG_FALLBACK_MIMES
    mime_disallowed = (
        bool(content_type)
        and content_type not in _GENERIC_BINARY_MIMES
        and content_type not in _ALLOWED_AVATAR_MIMES
        and not svg_xml_mime_ok
    )
    ext_disallowed = bool(ext) and ext not in _ALLOWED_AVATAR_EXTS
    if mime_disallowed or ext_disallowed:
        err_msg = _translate_profile_error("avatar_invalid_format", locale)
        ctx = await _profile_context(
            request,
            session,
            current_user,
            db_user=db_user,
            active_tab="profile",
            identity_error=err_msg,
        )
        if is_htmx:
            return templates.TemplateResponse(request, "partials/profile_identity_card.html", ctx)
        return templates.TemplateResponse(request, "profile.html", ctx, status_code=400)

    raw_bytes = await avatar_file.read(MAX_AVATAR_BYTES + 1)
    prev_upload = (
        db_user.avatar_value
        if AvatarService.is_file_avatar_type(db_user.avatar_type)
        else None
    )
    try:
        new_type, filename = AvatarService.save_uploaded_file(
            int(db_user.id or current_user.id),
            raw_bytes,
            filename_hint=clean_filename,
            content_type=content_type,
            previous_filename=prev_upload,
        )
    except AvatarValidationError as exc:
        err_msg = _translate_profile_error(f"avatar_{exc.code}", locale, fallback=str(exc))
        ctx = await _profile_context(
            request,
            session,
            current_user,
            db_user=db_user,
            active_tab="profile",
            identity_error=err_msg,
        )
        if is_htmx:
            return templates.TemplateResponse(request, "partials/profile_identity_card.html", ctx)
        return templates.TemplateResponse(request, "profile.html", ctx, status_code=400)

    db_user.avatar_type = new_type
    db_user.avatar_value = filename
    await session.commit()
    await session.refresh(db_user)

    if is_htmx:
        ctx = await _profile_context(
            request,
            session,
            current_user,
            db_user=db_user,
            active_tab="profile",
            identity_saved=_translate_profile_saved("avatar_updated", locale),
        )
        return _render_identity_htmx_with_oob(ctx)

    return RedirectResponse(url="/profile?tab=profile&saved=avatar_updated", status_code=303)


@router.post("/profile/avatar/preset", response_class=HTMLResponse)
async def select_profile_avatar_preset(
    request: Request,
    preset_id: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> Response:
    guard = _ensure_profile_access(request, current_user)
    if guard is not None:
        return guard

    is_htmx = request.headers.get("HX-Request") == "true"
    db_user = await _load_authenticated_db_user(session, current_user)
    locale = await _resolve_view_locale(request, session, current_user)

    try:
        valid_id = AvatarService.validate_preset_id(preset_id)
    except AvatarValidationError as exc:
        err_msg = _translate_profile_error(f"avatar_{exc.code}", locale, fallback=str(exc))
        ctx = await _profile_context(
            request,
            session,
            current_user,
            db_user=db_user,
            active_tab="profile",
            identity_error=err_msg,
        )
        if is_htmx:
            return templates.TemplateResponse(request, "partials/profile_identity_card.html", ctx)
        return templates.TemplateResponse(request, "profile.html", ctx, status_code=400)

    if AvatarService.is_file_avatar_type(db_user.avatar_type) and db_user.avatar_value:
        AvatarService.delete_avatar_file(db_user.avatar_value)

    db_user.avatar_type = "preset"
    db_user.avatar_value = valid_id
    await session.commit()
    await session.refresh(db_user)

    if is_htmx:
        ctx = await _profile_context(
            request,
            session,
            current_user,
            db_user=db_user,
            active_tab="profile",
            identity_saved=_translate_profile_saved("avatar_updated", locale),
        )
        return _render_identity_htmx_with_oob(ctx)

    return RedirectResponse(url="/profile?tab=profile&saved=avatar_updated", status_code=303)


@router.post("/profile/avatar/color", response_class=HTMLResponse)
async def select_profile_avatar_color(
    request: Request,
    avatar_color: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> Response:
    guard = _ensure_profile_access(request, current_user)
    if guard is not None:
        return guard

    is_htmx = request.headers.get("HX-Request") == "true"
    db_user = await _load_authenticated_db_user(session, current_user)
    locale = await _resolve_view_locale(request, session, current_user)

    try:
        valid_color = AvatarService.validate_avatar_color(avatar_color)
    except AvatarValidationError as exc:
        err_msg = _translate_profile_error(f"avatar_{exc.code}", locale, fallback=str(exc))
        ctx = await _profile_context(
            request,
            session,
            current_user,
            db_user=db_user,
            active_tab="profile",
            identity_error=err_msg,
        )
        if is_htmx:
            return templates.TemplateResponse(request, "partials/profile_identity_card.html", ctx)
        return templates.TemplateResponse(request, "profile.html", ctx, status_code=400)

    db_user.avatar_color = valid_color
    await session.commit()
    await session.refresh(db_user)

    if is_htmx:
        ctx = await _profile_context(
            request,
            session,
            current_user,
            db_user=db_user,
            active_tab="profile",
            identity_saved=_translate_profile_saved("avatar_color_updated", locale),
        )
        return _render_identity_htmx_with_oob(ctx)

    return RedirectResponse(url="/profile?tab=profile&saved=avatar_color_updated", status_code=303)


@router.post("/profile/avatar/reset", response_class=HTMLResponse)
async def reset_profile_avatar(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> Response:
    guard = _ensure_profile_access(request, current_user)
    if guard is not None:
        return guard

    is_htmx = request.headers.get("HX-Request") == "true"
    db_user = await _load_authenticated_db_user(session, current_user)
    locale = await _resolve_view_locale(request, session, current_user)

    if AvatarService.is_file_avatar_type(db_user.avatar_type) and db_user.avatar_value:
        AvatarService.delete_avatar_file(db_user.avatar_value)

    db_user.avatar_type = "initials"
    db_user.avatar_value = None
    await session.commit()
    await session.refresh(db_user)

    if is_htmx:
        ctx = await _profile_context(
            request,
            session,
            current_user,
            db_user=db_user,
            active_tab="profile",
            identity_saved=_translate_profile_saved("avatar_reset", locale),
        )
        return _render_identity_htmx_with_oob(ctx)

    return RedirectResponse(url="/profile?tab=profile&saved=avatar_reset", status_code=303)


@router.post("/profile/preferences", response_class=HTMLResponse)
async def update_profile_preferences(
    request: Request,
    theme_preference: str = Form(default=""),
    locale_preference: str | None = Form(default=None),
    locale: str | None = Form(default=None),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> Response:
    guard = _ensure_profile_access(request, current_user)
    if guard is not None:
        return guard

    is_htmx = request.headers.get("HX-Request") == "true"
    db_user = await _load_authenticated_db_user(session, current_user)
    prev_resolved_locale = await _resolve_view_locale(request, session, current_user)

    theme_loader = get_theme_loader_service()
    raw_theme = (theme_preference or "").strip().lower()
    if raw_theme in ("", "default", "workshop_default"):
        next_theme_pref: str | None = None
    elif theme_loader.is_valid_theme_choice(raw_theme):
        next_theme_pref = raw_theme
    else:
        err_msg = _translate_profile_error("invalid_theme", prev_resolved_locale)
        ctx = await _profile_context(
            request,
            session,
            current_user,
            db_user=db_user,
            active_tab="preferences",
            preferences_error=err_msg,
        )
        if is_htmx:
            return templates.TemplateResponse(request, "partials/profile_preferences_card.html", ctx)
        return templates.TemplateResponse(request, "profile.html", ctx, status_code=400)

    raw_loc = (locale_preference if locale_preference is not None else (locale or "")).strip().lower()
    if raw_loc in ("", "default", "system"):
        next_locale: str | None = None
    elif raw_loc in ("en", "de"):
        next_locale = raw_loc
    else:
        err_msg = _translate_profile_error("invalid_locale", prev_resolved_locale)
        ctx = await _profile_context(
            request,
            session,
            current_user,
            db_user=db_user,
            active_tab="preferences",
            preferences_error=err_msg,
        )
        if is_htmx:
            return templates.TemplateResponse(request, "partials/profile_preferences_card.html", ctx)
        return templates.TemplateResponse(request, "profile.html", ctx, status_code=400)

    db_user.theme_preference = next_theme_pref
    db_user.locale = next_locale
    await session.commit()
    await session.refresh(db_user)
    current_user.user = db_user

    kiosk_cfg = await SettingsService.get_effective_kiosk_config(session)
    effective_theme_mode = next_theme_pref or kiosk_cfg.kiosk_default_theme
    new_resolved_locale = (
        next_locale
        or get_i18n_service().normalize_locale(kiosk_cfg.kiosk_default_locale)
        or get_i18n_service().normalize_locale(get_settings().default_locale)
        or "en"
    )

    def _apply_locale_cookie(resp: Response) -> None:
        if next_locale in ("en", "de"):
            resp.set_cookie(
                key=LOCALE_COOKIE_NAME,
                value=next_locale,
                max_age=60 * 60 * 24 * 365,
                path="/",
                httponly=False,
                samesite="lax",
            )
        else:
            resp.delete_cookie(key=LOCALE_COOKIE_NAME, path="/")

    if is_htmx:
        if new_resolved_locale != prev_resolved_locale:
            redirect_url = f"/profile?{urlencode({'tab': 'preferences', 'saved': 'preferences_updated'})}"
            resp = Response(status_code=200, headers={"HX-Redirect": redirect_url})
            _apply_locale_cookie(resp)
            return resp

        ctx = await _profile_context(
            request,
            session,
            current_user,
            db_user=db_user,
            active_tab="preferences",
            preferences_saved=_translate_profile_saved("preferences_updated", new_resolved_locale),
            applied_theme_js=effective_theme_mode,
        )
        resp = templates.TemplateResponse(request, "partials/profile_preferences_card.html", ctx)
        _apply_locale_cookie(resp)
        return resp

    resp = RedirectResponse(
        url="/profile?tab=preferences&saved=preferences_updated",
        status_code=303,
    )
    _apply_locale_cookie(resp)
    return resp


@router.post("/profile/password", response_class=HTMLResponse)
async def update_profile_password(
    request: Request,
    current_password: str = Form(default=""),
    new_password: str = Form(default=""),
    confirm_password: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> Response:
    guard = _ensure_profile_access(request, current_user)
    if guard is not None:
        return guard

    is_htmx = request.headers.get("HX-Request") == "true"
    db_user = await _load_authenticated_db_user(session, current_user)
    locale = await _resolve_view_locale(request, session, current_user)

    error_code = ""
    if db_user.password_hash and not AuthService.verify_secret(db_user.password_hash, current_password):
        error_code = "wrong_current_password"
    elif not new_password or len(new_password) < 6:
        error_code = "password_too_short"
    elif new_password != confirm_password:
        error_code = "password_mismatch"

    if error_code:
        err_msg = _translate_profile_error(error_code, locale)
        ctx = await _profile_context(
            request,
            session,
            current_user,
            db_user=db_user,
            active_tab="security",
            password_error=err_msg,
        )
        if is_htmx:
            return templates.TemplateResponse(request, "partials/profile_security_card.html", ctx)
        return templates.TemplateResponse(request, "profile.html", ctx, status_code=400)

    AuthService.validate_password(new_password)
    db_user.password_hash = AuthService.hash_secret(new_password)
    await session.commit()
    await session.refresh(db_user)

    if is_htmx:
        ctx = await _profile_context(
            request,
            session,
            current_user,
            db_user=db_user,
            active_tab="security",
            password_saved=_translate_profile_saved("password_updated", locale),
        )
        resp: Response = templates.TemplateResponse(
            request,
            "partials/profile_security_card.html",
            ctx,
        )
    else:
        resp = RedirectResponse(
            url="/profile?tab=security&saved=password_updated",
            status_code=303,
        )

    if request.cookies.get(SESSION_COOKIE_NAME):
        method = (
            current_user.auth_method
            if current_user.auth_method in ("pin", "rfid", "oidc")
            else "password"
        )
        AuthService.set_session_cookie(
            resp,
            username=db_user.username,
            auth_method=method,
            kiosk_session=current_user.kiosk_session,
        )
    return resp


@router.post("/profile/pin", response_class=HTMLResponse)
async def update_profile_kiosk_pin(
    request: Request,
    kiosk_pin: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> Response:
    guard = _ensure_profile_access(request, current_user)
    if guard is not None:
        return guard

    is_htmx = request.headers.get("HX-Request") == "true"
    db_user = await _load_authenticated_db_user(session, current_user)
    locale = await _resolve_view_locale(request, session, current_user)

    error_code = ""
    error_fallback = ""
    clean_pin = ""
    try:
        clean_pin = AuthService.validate_pin_format(kiosk_pin)
    except AuthError as exc:
        error_code = "invalid_pin_format"
        error_fallback = str(exc)

    if not error_code:
        try:
            await AuthService.ensure_unique_active_pin(
                session,
                clean_pin,
                exclude_user_id=db_user.id,
            )
        except AuthError as exc:
            error_code = "pin_already_in_use"
            error_fallback = str(exc)

    if error_code:
        err_msg = _translate_profile_error(error_code, locale, fallback=error_fallback)
        ctx = await _profile_context(
            request,
            session,
            current_user,
            db_user=db_user,
            active_tab="security",
            pin_error=err_msg,
        )
        if is_htmx:
            return templates.TemplateResponse(request, "partials/profile_security_card.html", ctx)
        return templates.TemplateResponse(request, "profile.html", ctx, status_code=400)

    db_user.kiosk_pin_hash = AuthService.hash_secret(clean_pin)
    await session.commit()
    await session.refresh(db_user)

    if is_htmx:
        ctx = await _profile_context(
            request,
            session,
            current_user,
            db_user=db_user,
            active_tab="security",
            pin_saved=_translate_profile_saved("pin_updated", locale),
        )
        return templates.TemplateResponse(request, "partials/profile_security_card.html", ctx)

    return RedirectResponse(url="/profile?tab=security&saved=pin_updated", status_code=303)


@router.post("/profile/pin/delete", response_class=HTMLResponse)
async def delete_profile_kiosk_pin(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> Response:
    guard = _ensure_profile_access(request, current_user)
    if guard is not None:
        return guard

    is_htmx = request.headers.get("HX-Request") == "true"
    db_user = await _load_authenticated_db_user(session, current_user)
    locale = await _resolve_view_locale(request, session, current_user)

    db_user.kiosk_pin_hash = None
    await session.commit()
    await session.refresh(db_user)

    if is_htmx:
        ctx = await _profile_context(
            request,
            session,
            current_user,
            db_user=db_user,
            active_tab="security",
            pin_saved=_translate_profile_saved("pin_cleared", locale),
        )
        return templates.TemplateResponse(request, "partials/profile_security_card.html", ctx)

    return RedirectResponse(url="/profile?tab=security&saved=pin_cleared", status_code=303)


@router.post("/profile/rfid", response_class=HTMLResponse)
async def update_profile_rfid_badge(
    request: Request,
    rfid_uid: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> Response:
    guard = _ensure_profile_access(request, current_user)
    if guard is not None:
        return guard
    if not current_user.has_any_permission("user:manage", "system:admin"):
        raise HTTPException(status_code=403, detail="Missing required permission: user:manage")

    is_htmx = request.headers.get("HX-Request") == "true"
    db_user = await _load_authenticated_db_user(session, current_user)
    locale = await _resolve_view_locale(request, session, current_user)

    try:
        clean_uid = await AuthService.ensure_unique_rfid_uid(
            session,
            rfid_uid,
            exclude_user_id=db_user.id,
        )
    except AuthError as exc:
        err_code = "rfid_already_in_use" if "already" in str(exc).lower() else "rfid_invalid_format"
        err_msg = _translate_profile_error(err_code, locale, fallback=str(exc))
        ctx = await _profile_context(
            request,
            session,
            current_user,
            db_user=db_user,
            active_tab="security",
            rfid_error=err_msg,
        )
        if is_htmx:
            return templates.TemplateResponse(request, "partials/profile_security_card.html", ctx)
        return templates.TemplateResponse(request, "profile.html", ctx, status_code=400)

    db_user.rfid_uid = clean_uid
    await session.commit()
    await session.refresh(db_user)

    if is_htmx:
        ctx = await _profile_context(
            request,
            session,
            current_user,
            db_user=db_user,
            active_tab="security",
            rfid_saved=_translate_profile_saved("rfid_updated", locale),
        )
        return templates.TemplateResponse(request, "partials/profile_security_card.html", ctx)

    return RedirectResponse(url="/profile?tab=security&saved=rfid_updated", status_code=303)


@router.post("/profile/rfid/delete", response_class=HTMLResponse)
async def delete_profile_rfid_badge(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> Response:
    guard = _ensure_profile_access(request, current_user)
    if guard is not None:
        return guard
    if not current_user.has_any_permission("user:manage", "system:admin"):
        raise HTTPException(status_code=403, detail="Missing required permission: user:manage")

    is_htmx = request.headers.get("HX-Request") == "true"
    db_user = await _load_authenticated_db_user(session, current_user)
    locale = await _resolve_view_locale(request, session, current_user)

    db_user.rfid_uid = None
    await session.commit()
    await session.refresh(db_user)

    if is_htmx:
        ctx = await _profile_context(
            request,
            session,
            current_user,
            db_user=db_user,
            active_tab="security",
            rfid_saved=_translate_profile_saved("rfid_cleared", locale),
        )
        return templates.TemplateResponse(request, "partials/profile_security_card.html", ctx)

    return RedirectResponse(url="/profile?tab=security&saved=rfid_cleared", status_code=303)


@router.post("/profile/mfa/setup", response_class=HTMLResponse)
async def start_profile_mfa_setup(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> Response:
    guard = _ensure_profile_access(request, current_user)
    if guard is not None:
        return guard

    is_htmx = request.headers.get("HX-Request") == "true"
    db_user = await _load_authenticated_db_user(session, current_user)
    secret = AuthService.generate_totp_secret()
    uri = AuthService.build_totp_uri(secret, db_user.username)
    qr_uri = AuthService.generate_totp_qr_data_uri(uri)
    setup_token = AuthService.create_mfa_setup_token(db_user.id, secret)

    ctx = await _profile_context(
        request,
        session,
        current_user,
        db_user=db_user,
        active_tab="security",
        mfa_setup_secret=secret,
        mfa_setup_token=setup_token,
        mfa_qr_uri=qr_uri,
    )
    tpl = "partials/profile_security_card.html" if is_htmx else "profile.html"
    return templates.TemplateResponse(request, tpl, ctx)


@router.post("/profile/mfa/enable", response_class=HTMLResponse)
async def enable_profile_mfa(
    request: Request,
    setup_token: str = Form(default=""),
    totp_code: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> Response:
    guard = _ensure_profile_access(request, current_user)
    if guard is not None:
        return guard

    is_htmx = request.headers.get("HX-Request") == "true"
    db_user = await _load_authenticated_db_user(session, current_user)
    locale = await _resolve_view_locale(request, session, current_user)
    secret = AuthService.verify_mfa_setup_token(setup_token, db_user.id)

    if not secret:
        ctx = await _profile_context(
            request,
            session,
            current_user,
            db_user=db_user,
            active_tab="security",
            mfa_error=get_i18n_service().translate("profile.mfa_setup_expired_msg", locale=locale),
        )
        tpl = "partials/profile_security_card.html" if is_htmx else "profile.html"
        return templates.TemplateResponse(request, tpl, ctx)

    try:
        recovery_codes = await AuthService.enable_user_mfa(
            session,
            user=db_user,
            secret=secret,
            code=totp_code,
        )
    except AuthError:
        uri = AuthService.build_totp_uri(secret, db_user.username)
        qr_uri = AuthService.generate_totp_qr_data_uri(uri)
        ctx = await _profile_context(
            request,
            session,
            current_user,
            db_user=db_user,
            active_tab="security",
            mfa_error=get_i18n_service().translate("profile.mfa_invalid_code_msg", locale=locale),
            mfa_setup_secret=secret,
            mfa_setup_token=setup_token,
            mfa_qr_uri=qr_uri,
        )
        tpl = "partials/profile_security_card.html" if is_htmx else "profile.html"
        return templates.TemplateResponse(request, tpl, ctx)

    ctx = await _profile_context(
        request,
        session,
        current_user,
        db_user=db_user,
        active_tab="security",
        mfa_saved=get_i18n_service().translate("profile.mfa_enabled_msg", locale=locale),
        mfa_recovery_codes=recovery_codes,
    )
    tpl = "partials/profile_security_card.html" if is_htmx else "profile.html"
    return templates.TemplateResponse(request, tpl, ctx)


@router.post("/profile/mfa/disable", response_class=HTMLResponse)
async def disable_profile_mfa(
    request: Request,
    current_password: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> Response:
    guard = _ensure_profile_access(request, current_user)
    if guard is not None:
        return guard

    is_htmx = request.headers.get("HX-Request") == "true"
    db_user = await _load_authenticated_db_user(session, current_user)
    locale = await _resolve_view_locale(request, session, current_user)

    try:
        await AuthService.disable_user_mfa(
            session,
            user=db_user,
            current_password=current_password,
            require_password=True,
        )
    except AuthError:
        ctx = await _profile_context(
            request,
            session,
            current_user,
            db_user=db_user,
            active_tab="security",
            mfa_error=_translate_profile_error("wrong_current_password", locale),
        )
        tpl = "partials/profile_security_card.html" if is_htmx else "profile.html"
        return templates.TemplateResponse(request, tpl, ctx)

    if is_htmx:
        ctx = await _profile_context(
            request,
            session,
            current_user,
            db_user=db_user,
            active_tab="security",
            mfa_saved=get_i18n_service().translate("profile.mfa_disabled_msg", locale=locale),
        )
        return templates.TemplateResponse(request, "partials/profile_security_card.html", ctx)

    return RedirectResponse(url="/profile?tab=security", status_code=303)
