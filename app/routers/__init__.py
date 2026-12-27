from app.routers.api import router as api_router
from app.routers.assistant import router as assistant_router
from app.routers.dashboard import router as dashboard_router
from app.routers.domain_plugins import router as domain_plugins_router
from app.routers.hardware import router as hardware_router
from app.routers.help import router as help_router
from app.routers.kicad import router as kicad_router
from app.routers.pcb_inspector import router as pcb_inspector_router
from app.routers.profile import router as profile_router
from app.routers.procurement import router as procurement_router
from app.routers.projects import router as projects_router
from app.routers.views import router as views_router
from app.routers.wiki import router as wiki_router

__all__ = [
    "api_router",
    "assistant_router",
    "dashboard_router",
    "domain_plugins_router",
    "hardware_router",
    "help_router",
    "kicad_router",
    "pcb_inspector_router",
    "profile_router",
    "procurement_router",
    "projects_router",
    "views_router",
    "wiki_router",
]
