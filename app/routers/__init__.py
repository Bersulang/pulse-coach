from app.routers.diet import router as diet_router
from app.routers.plans import router as plans_router
from app.routers.telemetry import router as telemetry_router

__all__ = ["diet_router", "plans_router", "telemetry_router"]
