from fastapi import FastAPI

import app.common.exceptions as exceptions

app = FastAPI(title="pulse-agent Agent API")
exceptions.register_exception_handlers(app)


@app.get("/")
def health_check():
    return {"status": "ok", "message": "pulse-agent backend is running!"}
