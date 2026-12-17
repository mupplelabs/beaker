from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Request, Response
from fastapi.exception_handlers import http_exception_handler as fastapi_http_exception_handler
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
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

    WikiIndexService.start_background_watcher()
    BambuService.start_background_listener()
    try:
        yield
    finally:
        await BambuService.stop_background_listener()
        await WikiIndexService.stop_background_watcher()
        LocationHardwareService.cancel_all_auto_off()
        await dispose_engine()


def create_app() -> FastAPI:
    settings = get_settings()
    settings.uploads_dir.mkdir(parents=True, exist_ok=True)
    settings.avatars_dir.mkdir(parents=True, exist_ok=True)
    settings.custom_themes_dir.mkdir(parents=True, exist_ok=True)
    settings.custom_theme_assets_dir.mkdir(parents=True, exist_ok=True)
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
        if exc.status_code == 403:
            path = request.url.path or "/"
            accept = (request.headers.get("accept") or "").lower()
            is_html_nav = (
                request.method in ("GET", "HEAD")
                and path != "/"
                and not path.startswith("/api/")
                and request.headers.get("HX-Request") != "true"
                and "text/html" in accept
                and "application/json" not in accept
            )
            if is_html_nav:
                resp = RedirectResponse(url="/", status_code=303)
                AuthService.set_flash_cookie(
                    resp,
                    {
                        "type": "forbidden",
                        "detail": str(exc.detail or "Forbidden"),
                        "path": path,
                    },
                )
                return resp
        return await fastapi_http_exception_handler(request, exc)

    @application.middleware("http")
    async def auth_setup_and_sliding_session_middleware(request: Request, call_next):
        curr_settings = get_settings()
        path = request.url.path or "/"

        if (
            curr_settings.auth_mode == "local"
            and path != "/health"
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

    @application.get("/health", tags=["health"])
    async def root_health_check(
        _current_user: CurrentUserContext = Depends(get_current_user),
    ) -> dict[str, str]:
        return {"status": "ok"}

    application.include_router(api_router)
    application.include_router(assistant_router)
    application.include_router(hardware_router)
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
