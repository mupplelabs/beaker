from __future__ import annotations

from contextlib import asynccontextmanager
import json
import logging
import mimetypes
import sys

from fastapi import Depends, FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
import httpx
from sqlalchemy.exc import OperationalError, SQLAlchemyError
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.config import get_settings
from app.services.llm_service import _self_app_origin
from app.database import dispose_engine, get_session_factory, init_db
from app.routers import (
    api_router,
    assistant_router,
    dashboard_router,
    domain_plugins_router,
    hardware_router,
    help_router,
    kicad_router,
    pcb_inspector_router,
    procurement_router,
    profile_router,
    projects_router,
    views_router,
    wiki_router,
)
from app.services import (
    FLASH_COOKIE_NAME,
    SESSION_COOKIE_NAME,
    AuthRedirectException,
    AuthService,
    CategoryResolverService,
    CurrentUserContext,
    InventoryService,
    LocationHardwareService,
    WikiIndexService,
    get_current_user,
    get_dashboard_widget_loader_service,
    get_distributor_loader_service,
    get_i18n_service,
    get_plugin_loader_service,
    get_theme_loader_service,
    get_tool_loader_service,
)

_SETUP_EXEMPT_PREFIXES: tuple[str, ...] = (
    "/static/",
    "/uploads/",
    "/avatars/",
    "/custom-themes/",
    "/setup",
    "/auth/setup",
    "/api/auth/setup",
    "/api/health",
    "/api/locale/",
    "/lang/",
)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    settings = get_settings()
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    settings.uploads_dir.mkdir(parents=True, exist_ok=True)
    settings.avatars_dir.mkdir(parents=True, exist_ok=True)
    settings.backups_dir.mkdir(parents=True, exist_ok=True)
    settings.custom_themes_dir.mkdir(parents=True, exist_ok=True)
    settings.custom_theme_assets_dir.mkdir(parents=True, exist_ok=True)
    settings.custom_plugins_dir.mkdir(parents=True, exist_ok=True)
    settings.custom_tools_dir.mkdir(parents=True, exist_ok=True)
    settings.custom_distributors_dir.mkdir(parents=True, exist_ok=True)
    settings.custom_widgets_dir.mkdir(parents=True, exist_ok=True)
    settings.wiki_dir.mkdir(parents=True, exist_ok=True)
    settings.attachments_dir.mkdir(parents=True, exist_ok=True)
    settings.datasheets_dir.mkdir(parents=True, exist_ok=True)
    settings.literature_dir.mkdir(parents=True, exist_ok=True)
    get_theme_loader_service().reload_themes()
    get_plugin_loader_service().reload_plugins()
    get_tool_loader_service().reload_tools()
    get_distributor_loader_service().reload_plugins()
    get_dashboard_widget_loader_service().reload_widgets()
    get_i18n_service().reload()

    await init_db()
    session_factory = get_session_factory()
    async with session_factory() as session:
        await AuthService.bootstrap_startup(session)
        await CategoryResolverService.seed_all_plugins(session)
        await InventoryService.bootstrap_starter_taxonomy(session)
        await WikiIndexService.seed_system_categories(session)
        await WikiIndexService.sync_all(session)

    from app.services.integrations.bambu_service import BambuService
    from app.services.lending_service import LendingService

    WikiIndexService.start_background_watcher()
    BambuService.start_background_listener()
    LendingService.start_overdue_checker()
    try:
        yield
    finally:
        await LendingService.stop_overdue_checker()
        await BambuService.stop_background_listener()
        await WikiIndexService.stop_background_watcher()
        LocationHardwareService.cancel_all_auto_off()
        await dispose_engine()


def _configure_logging() -> None:
    """Configure root logging so app/service/plugin loggers format level and logger name consistently."""
    if "pytest" in sys.modules:
        return
    root = logging.getLogger()
    if not root.handlers:
        logging.basicConfig(
            level=logging.INFO,
            format="%(levelname)s: [%(name)s] %(message)s",
        )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def create_app() -> FastAPI:
    _configure_logging()
    settings = get_settings()
    settings.uploads_dir.mkdir(parents=True, exist_ok=True)
    settings.avatars_dir.mkdir(parents=True, exist_ok=True)
    settings.custom_themes_dir.mkdir(parents=True, exist_ok=True)
    settings.custom_theme_assets_dir.mkdir(parents=True, exist_ok=True)
    settings.custom_plugins_dir.mkdir(parents=True, exist_ok=True)
    settings.custom_tools_dir.mkdir(parents=True, exist_ok=True)
    settings.custom_distributors_dir.mkdir(parents=True, exist_ok=True)
    settings.custom_widgets_dir.mkdir(parents=True, exist_ok=True)
    settings.wiki_dir.mkdir(parents=True, exist_ok=True)
    settings.attachments_dir.mkdir(parents=True, exist_ok=True)
    settings.datasheets_dir.mkdir(parents=True, exist_ok=True)
    settings.literature_dir.mkdir(parents=True, exist_ok=True)
    get_plugin_loader_service().reload_plugins()
    get_tool_loader_service().reload_tools()
    get_distributor_loader_service().reload_plugins()
    get_dashboard_widget_loader_service().reload_widgets()
    get_i18n_service().reload()

    application = FastAPI(
        title="BEAKER — Workshop Inventory & Smart-Shelf Kiosk",
        version=settings.app_version,
        lifespan=lifespan,
    )

    def _resolve_error_locale(request: Request) -> str:
        cookie_lang = (request.cookies.get("beaker_locale") or "").strip().lower()
        if cookie_lang in ("de", "en"):
            return cookie_lang
        accept_lang = (request.headers.get("accept-language") or "").lower()
        if accept_lang.startswith("de") or ",de" in accept_lang:
            return "de"
        return "en"

    def _build_error_response(
        request: Request,
        *,
        status_code: int,
        code: str,
        message: str,
        detail: str | dict | list,
        extra_headers: dict[str, str] | None = None,
    ) -> Response:
        is_system_error = status_code >= 500
        error_type = "system_error" if is_system_error else "client_error"
        is_structured_detail = isinstance(detail, (dict, list))
        detail_str = json.dumps(detail, ensure_ascii=False) if is_structured_detail else (detail or "")
        clean_detail = (detail_str or message or code).replace("\r", " ").replace("\n", " ").strip()
        path = request.url.path or "/"
        accept = (request.headers.get("accept") or "").lower()
        is_htmx = request.headers.get("HX-Request") == "true"

        if status_code == 403:
            is_html_nav = (
                request.method in ("GET", "HEAD")
                and path != "/"
                and not path.startswith("/api/")
                and not is_htmx
                and "text/html" in accept
                and "application/json" not in accept
            )
            if is_html_nav:
                resp = RedirectResponse(url="/", status_code=303)
                AuthService.set_flash_cookie(
                    resp,
                    {
                        "type": "forbidden",
                        "detail": clean_detail or "Forbidden",
                        "path": path,
                    },
                )
                return resp

        if is_htmx:
            from app.routers.views import templates

            locale = _resolve_error_locale(request)
            t_fn = get_i18n_service().make_translator(locale)
            headers: dict[str, str] = {
                "HX-Retarget": "#global-error-banner-slot",
                "HX-Reswap": "innerHTML",
                "X-Error-Detail": clean_detail[:512],
            }
            if extra_headers:
                for k, v in extra_headers.items():
                    headers.setdefault(k, v)
            if is_system_error:
                headers["HX-Trigger"] = json.dumps(
                    {
                        "beaker:system-error": {
                            "code": code,
                            "message": message,
                            "status": status_code,
                        }
                    }
                )
            return templates.TemplateResponse(
                request,
                "partials/_error_banner.html",
                {
                    "t": t_fn,
                    "locale": locale,
                    "status_code": status_code,
                    "error_type": error_type,
                    "error_code": code,
                    "message": message,
                    "detail": clean_detail,
                },
                status_code=status_code,
                headers=headers,
            )

        is_html_request = (
            not path.startswith("/api/")
            and "text/html" in accept
            and "application/json" not in accept
        )
        if is_html_request:
            from app.routers.views import templates

            locale = _resolve_error_locale(request)
            t_fn = get_i18n_service().make_translator(locale)
            return templates.TemplateResponse(
                request,
                "error.html",
                {
                    "t": t_fn,
                    "locale": locale,
                    "status_code": status_code,
                    "error_type": error_type,
                    "error_code": code,
                    "message": message,
                    "error_detail": clean_detail,
                },
                status_code=status_code,
                headers=extra_headers,
            )

        json_headers = dict(extra_headers or {})
        json_headers.setdefault("X-Error-Detail", clean_detail[:512])
        return JSONResponse(
            status_code=status_code,
            content={
                "error": True,
                "error_type": error_type,
                "code": code,
                "message": message,
                "detail": detail if is_structured_detail else clean_detail,
            },
            headers=json_headers,
        )

    _STATUS_CODE_MAP: dict[int, tuple[str, str]] = {
        400: ("BAD_REQUEST", "Bad request"),
        401: ("UNAUTHORIZED", "Authentication required"),
        403: ("FORBIDDEN", "Access denied"),
        404: ("NOT_FOUND", "Resource not found"),
        409: ("CONFLICT", "Request conflict"),
        422: ("VALIDATION_ERROR", "Request validation failed"),
        500: ("INTERNAL_ERROR", "Internal server error"),
        502: ("BAD_GATEWAY", "Upstream service error"),
        503: ("SERVICE_UNAVAILABLE", "Service temporarily unavailable"),
        504: ("GATEWAY_TIMEOUT", "Upstream service timed out"),
    }

    @application.exception_handler(AuthRedirectException)
    async def auth_redirect_exception_handler(_request: Request, exc: AuthRedirectException) -> Response:
        if exc.hx_redirect:
            return Response(status_code=exc.status_code, headers={"HX-Redirect": exc.url})
        resp = RedirectResponse(url=exc.url, status_code=exc.status_code)
        if exc.flash_payload:
            AuthService.set_flash_cookie(resp, exc.flash_payload)
        return resp

    @application.exception_handler(StarletteHTTPException)
    async def html_friendly_http_exception_handler(
        request: Request,
        exc: StarletteHTTPException,
    ) -> Response:
        code, default_msg = _STATUS_CODE_MAP.get(
            exc.status_code,
            (f"HTTP_{exc.status_code}", "Request failed" if exc.status_code < 500 else "System error"),
        )
        raw_detail = exc.detail
        if isinstance(raw_detail, (dict, list)):
            detail: str | dict | list = raw_detail
            if isinstance(raw_detail, dict) and isinstance(raw_detail.get("message"), str) and raw_detail["message"].strip():
                detail_msg = raw_detail["message"].strip()
                message = detail_msg if (exc.status_code < 500 and len(detail_msg) <= 120) else default_msg
            else:
                message = default_msg
        else:
            detail = str(raw_detail) if raw_detail else default_msg
            message = detail if (exc.status_code < 500 and len(detail) <= 120) else default_msg
        return _build_error_response(
            request,
            status_code=exc.status_code,
            code=code,
            message=message,
            detail=detail,
            extra_headers=dict(exc.headers) if exc.headers else None,
        )

    @application.exception_handler(RequestValidationError)
    async def validation_exception_handler(
        request: Request,
        exc: RequestValidationError,
    ) -> Response:
        errors = exc.errors() or []
        detail_parts = []
        for err in errors[:5]:
            loc = ".".join(str(x) for x in err.get("loc", []))
            msg = str(err.get("msg", "Invalid value"))
            detail_parts.append(f"{loc}: {msg}" if loc else msg)
        detail = "; ".join(detail_parts) or "Validation error"
        return _build_error_response(
            request,
            status_code=422,
            code="VALIDATION_ERROR",
            message="Request validation failed",
            detail=detail,
        )

    @application.exception_handler(SQLAlchemyError)
    async def sqlalchemy_exception_handler(
        request: Request,
        exc: SQLAlchemyError,
    ) -> Response:
        logging.getLogger("beaker.error").exception("Database error on %s", request.url.path)
        is_operational = isinstance(exc, OperationalError)
        return _build_error_response(
            request,
            status_code=503 if is_operational else 500,
            code="DATABASE_UNAVAILABLE" if is_operational else "DATABASE_ERROR",
            message="Database operation failed",
            detail=exc.__class__.__name__,
        )

    @application.exception_handler(httpx.TimeoutException)
    async def httpx_timeout_exception_handler(
        request: Request,
        exc: httpx.TimeoutException,
    ) -> Response:
        logging.getLogger("beaker.error").warning("Upstream timeout on %s: %s", request.url.path, exc)
        return _build_error_response(
            request,
            status_code=504,
            code="UPSTREAM_TIMEOUT",
            message="Upstream service request timed out",
            detail=str(exc) or exc.__class__.__name__,
        )

    @application.exception_handler(httpx.ConnectError)
    async def httpx_connect_exception_handler(
        request: Request,
        exc: httpx.ConnectError,
    ) -> Response:
        logging.getLogger("beaker.error").warning("Upstream connect error on %s: %s", request.url.path, exc)
        return _build_error_response(
            request,
            status_code=502,
            code="UPSTREAM_CONNECT_ERROR",
            message="Failed to connect to upstream service",
            detail=str(exc) or exc.__class__.__name__,
        )

    @application.exception_handler(Exception)
    async def unhandled_exception_handler(
        request: Request,
        exc: Exception,
    ) -> Response:
        logging.getLogger("beaker.error").exception("Unhandled exception on %s", request.url.path)
        return _build_error_response(
            request,
            status_code=500,
            code="INTERNAL_ERROR",
            message="Unexpected internal server error",
            detail=exc.__class__.__name__,
        )

    @application.middleware("http")
    async def auth_setup_and_sliding_session_middleware(request: Request, call_next):
        curr_settings = get_settings()
        path = request.url.path or "/"

        if (
            curr_settings.auth_mode == "local"
            and not path.startswith(_SETUP_EXEMPT_PREFIXES)
        ):
            session_factory = get_session_factory()
            async with session_factory() as session:
                setup_needed = await AuthService.needs_initial_setup(session)
                if setup_needed:
                    await AuthService.bootstrap_startup(session)
                    setup_needed = await AuthService.needs_initial_setup(session)
            if setup_needed:
                accept = (request.headers.get("accept") or "").lower()
                if (
                    path.startswith("/api/")
                    or request.headers.get("HX-Request") == "true"
                    or "application/json" in accept
                ):
                    return JSONResponse(
                        status_code=503,
                        content={
                            "detail": "Initial administrator setup required at /setup",
                            "setup_required": True,
                        },
                    )
                return RedirectResponse(url="/setup", status_code=303)

        origin_tok = _self_app_origin.set(str(request.base_url))
        try:
            response = await call_next(request)
        finally:
            _self_app_origin.reset(origin_tok)

        # Avoid overwriting explicit Set-Cookie headers emitted by login/logout routes
        has_explicit_session_cookie = any(
            k.lower() == "set-cookie" and SESSION_COOKIE_NAME in v
            for k, v in response.headers.raw
            if isinstance(k, bytes) and isinstance(v, bytes)
            for k, v in [(k.decode("latin1"), v.decode("latin1"))]
        )
        if not has_explicit_session_cookie:
            refreshed = getattr(request.state, "beaker_refreshed_session_token", None)
            if refreshed:
                response.set_cookie(
                    key=SESSION_COOKIE_NAME,
                    value=refreshed,
                    httponly=True,
                    samesite="lax",
                    path="/",
                )
            elif getattr(request.state, "beaker_clear_session_cookie", False):
                response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")

        if getattr(request.state, "beaker_clear_flash_cookie", False):
            has_explicit_flash_cookie = any(
                k.lower() == "set-cookie" and FLASH_COOKIE_NAME in v
                for k, v in response.headers.raw
                if isinstance(k, bytes) and isinstance(v, bytes)
                for k, v in [(k.decode("latin1"), v.decode("latin1"))]
            )
            if not has_explicit_flash_cookie:
                response.delete_cookie(key=FLASH_COOKIE_NAME, path="/")

        return response

    mimetypes.add_type("application/wasm", ".wasm")
    static_dir = settings.repo_root / "app" / "static"
    static_dir.mkdir(parents=True, exist_ok=True)
    application.mount("/static", StaticFiles(directory=str(static_dir)), name="static")
    application.mount("/uploads", StaticFiles(directory=str(settings.uploads_dir)), name="uploads")
    application.mount(
        "/custom-themes/assets",
        StaticFiles(directory=str(settings.custom_theme_assets_dir)),
        name="custom_theme_assets",
    )
    application.mount(
        "/custom-themes",
        StaticFiles(directory=str(settings.custom_themes_dir)),
        name="custom_themes",
    )

    application.include_router(api_router)
    application.include_router(assistant_router)
    application.include_router(hardware_router)
    application.include_router(help_router)
    application.include_router(kicad_router)
    application.include_router(pcb_inspector_router)
    application.include_router(profile_router)
    application.include_router(projects_router)
    application.include_router(wiki_router)
    application.include_router(dashboard_router)
    application.include_router(domain_plugins_router)
    application.include_router(procurement_router)
    application.include_router(views_router)
    return application


app = create_app()
