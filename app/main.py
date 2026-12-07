from fastapi import FastAPI

from app.common.exceptions import register_exception_handlers

app = FastAPI(title="Pulse-Coach API", version="0.1.0")
register_exception_handlers(app)


@app.get("/")
def health_check() -> dict[str, str]:
    return {"status": "ok", "message": "Pulse-Coach backend is running!"}
