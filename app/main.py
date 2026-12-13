from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from app.config import get_settings
from app.database import dispose_engine, get_session_factory, init_db
from app.routers import api_router, hardware_router, projects_router, views_router
from app.services import (
    AuthService,
    CategoryResolverService,
    InventoryService,
    LocationHardwareService,
    get_i18n_service,
    get_plugin_loader_service,
    get_theme_loader_service,
    get_tool_loader_service,
)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    settings = get_settings()
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    settings.uploads_dir.mkdir(parents=True, exist_ok=True)
    settings.backups_dir.mkdir(parents=True, exist_ok=True)
    settings.custom_themes_dir.mkdir(parents=True, exist_ok=True)
    settings.custom_theme_assets_dir.mkdir(parents=True, exist_ok=True)
    settings.custom_tools_dir.mkdir(parents=True, exist_ok=True)
    get_theme_loader_service().reload_themes()
    get_plugin_loader_service().reload_plugins()
    get_tool_loader_service().reload_tools()
    get_i18n_service().reload()

    await init_db()
    session_factory = get_session_factory()
    async with session_factory() as session:
        await AuthService.bootstrap_defaults(session)
        await CategoryResolverService.seed_all_plugins(session)
        await InventoryService.bootstrap_starter_taxonomy(session)

    yield
    LocationHardwareService.cancel_all_auto_off()
    await dispose_engine()


def create_app() -> FastAPI:
    settings = get_settings()
    settings.uploads_dir.mkdir(parents=True, exist_ok=True)
    settings.custom_themes_dir.mkdir(parents=True, exist_ok=True)
    settings.custom_theme_assets_dir.mkdir(parents=True, exist_ok=True)
    settings.custom_tools_dir.mkdir(parents=True, exist_ok=True)
    get_plugin_loader_service().reload_plugins()
    get_tool_loader_service().reload_tools()
    get_i18n_service().reload()

    application = FastAPI(
        title="BEAKER — Workshop Inventory & Smart-Shelf Kiosk",
        version=settings.app_version,
        lifespan=lifespan,
    )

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
    application.include_router(hardware_router)
    application.include_router(projects_router)
    application.include_router(views_router)
    return application


app = create_app()
