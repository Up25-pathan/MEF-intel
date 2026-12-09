from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from . import models  # noqa: F401 - register every table before creating schema
from .api import router
from .config import settings
from .database import Base, engine
from .database import SessionLocal
from .models import User
from sqlalchemy import update

app = FastAPI(title="SINAMONT Applied AI Workbench API", version="2.0.0",
              description="Internal FDE delivery, controlled agent evaluation, human review and release evidence.")
cors_origins = [x.strip() for x in settings.cors_origins.split(",") if x.strip()] or ["http://localhost:5173", "http://127.0.0.1:5173"]
app.add_middleware(CORSMiddleware, allow_origins=cors_origins,
                   allow_credentials=True, allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"], allow_headers=["Authorization", "Content-Type"])
app.include_router(router, prefix="/api/v1")


@app.on_event("startup")
def initialize():
    if len(settings.jwt_secret) < 32:
        raise RuntimeError("Set JWT_SECRET to a unique secret with at least 32 characters before starting the API")
    Base.metadata.create_all(bind=engine)
    # Preserve account IDs/password hashes while translating the prior app's role names.
    with SessionLocal.begin() as db:
        role_map = {"Operator": "SME Reviewer", "Quality Engineer": "SME Reviewer",
                    "Process Engineer": "FDE Engineer", "Manufacturing Manager": "Release Approver"}
        for old_role, new_role in role_map.items():
            db.execute(update(User).where(User.role == old_role).values(role=new_role))


@app.get("/health")
def health():
    return {"status": "ok", "service": "sinamont-applied-ai-workbench-api", "version": app.version}
