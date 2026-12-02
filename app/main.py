from fastapi import FastAPI

app = FastAPI(title = "pulse-agent Agent API")

@app.get("/")
def health_check():
    return {"status": "ok", "message": "pulse-agent backend is running!"}