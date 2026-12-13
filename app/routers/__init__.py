from app.routers.api import router as api_router
from app.routers.hardware import router as hardware_router
from app.routers.projects import router as projects_router
from app.routers.views import router as views_router

__all__ = ["api_router", "hardware_router", "projects_router", "views_router"]
