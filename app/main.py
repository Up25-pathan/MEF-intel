from pathlib import Path
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from . import models  # noqa: F401 - register every table before creating schema
from .api import router
from .config import settings
from .database import Base, engine

app = FastAPI(title="SINAMONT Manufacturing Intelligence API", version="1.0.0",
              description="Organization-scoped manufacturing assessments, measurements, quality and approvals.")
app.add_middleware(CORSMiddleware, allow_origins=[x.strip() for x in settings.cors_origins.split(",") if x.strip()],
                   allow_credentials=True, allow_methods=["GET", "POST", "PATCH", "DELETE"], allow_headers=["Authorization", "Content-Type"])
app.include_router(router, prefix="/api/v1")


@app.on_event("startup")
def initialize():
    if len(settings.jwt_secret) < 32:
        raise RuntimeError("Set JWT_SECRET to a unique secret with at least 32 characters before starting the API")
    Base.metadata.create_all(bind=engine)


@app.get("/health")
def health():
    return {"status": "ok", "service": "manufacturing-evaluation-api"}


static_dir = Path(settings.static_root)
if static_dir.is_dir():
    app.mount("/", StaticFiles(directory=str(static_dir), html=True), name="frontend")
