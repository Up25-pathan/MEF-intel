import asyncio
from datetime import datetime, timezone
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from . import models  # noqa: F401 - register every table before creating schema
from .api import router
from .bootstrap_env import bootstrap_from_environment
from .config import settings
from .database import Base, engine
from .database import SessionLocal
from .models import EvalRun, Trial, User
from sqlalchemy import select, update

app = FastAPI(title="SINAMONT Applied AI Workbench API", version="2.0.0",
              description="Internal FDE delivery, controlled agent evaluation, human review and release evidence.")
cors_origins = [x.strip() for x in settings.cors_origins.split(",") if x.strip()] or ["http://localhost:5173", "http://127.0.0.1:5173"]
app.add_middleware(CORSMiddleware, allow_origins=cors_origins,
                   allow_credentials=True, allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"], allow_headers=["Authorization", "Content-Type"])
app.include_router(router, prefix="/api/v1")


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
        # A process restart interrupts an in-progress model call. Keep it visible and
        # failed so an engineer can inspect the trace and rerun it; queued runs survive.
        db.execute(update(EvalRun).where(EvalRun.status == "running").values(
            status="failed", error="API restarted while this trial run was in progress", finished_at=datetime.now(timezone.utc)))
        db.execute(update(Trial).where(Trial.status == "running").values(
            status="failed", error="API restarted while this trial was in progress", outcome={"passed": False, "graded": False}, finished_at=datetime.now(timezone.utc)))
    bootstrap_from_environment()


async def evaluation_worker():
    from .runner import execute
    while True:
        with SessionLocal() as db:
            run_id = db.scalar(select(EvalRun.id).where(EvalRun.status == "queued").order_by(EvalRun.created_at).limit(1))
        if run_id:
            await asyncio.to_thread(execute, run_id)
        else:
            await asyncio.sleep(1)


@app.on_event("startup")
async def start_evaluation_worker():
    initialize()
    app.state.eval_worker = asyncio.create_task(evaluation_worker())


@app.on_event("shutdown")
async def stop_evaluation_worker():
    worker = getattr(app.state, "eval_worker", None)
    if worker:
        worker.cancel()
        try:
            await worker
        except asyncio.CancelledError:
            pass


@app.get("/health")
def health():
    return {"status": "ok", "service": "sinamont-applied-ai-workbench-api", "version": app.version}
