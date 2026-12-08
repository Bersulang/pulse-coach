from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.common.exceptions import register_exception_handlers
from app.routers import plans_router

app = FastAPI(title="Pulse-Coach API", version="0.1.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:3000", "http://127.0.0.1:3000"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
register_exception_handlers(app)
app.include_router(plans_router)


@app.get("/")
def health_check() -> dict[str, str]:
    return {"status": "ok", "message": "Pulse-Coach backend is running!"}
