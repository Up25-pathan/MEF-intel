# SINAMONT Applied AI Workbench API

Backend-only FastAPI service for SINAMONT's internal Forward Deployed Engineering delivery and evaluation workbench. The React frontend remains local and calls this API; frontend files are intentionally excluded from this repository.

## Render deployment

This backend repository is connected to Render for API deployment. Render builds the Dockerfile remotely; Docker does not need to be installed on the developer's computer. Keep `CORS_ORIGINS` set to `http://localhost:5173,http://127.0.0.1:5173` for the local UI. Health is `/health`, API routes are under `/api/v1`, and OpenAPI is `/docs`.

Set `JWT_SECRET` (Render's generated value is suitable) and `DATABASE_URL`. Add `OPENAI_API_KEY` and/or `ANTHROPIC_API_KEY` to the Render service only if that provider will run evaluations. Provider keys remain server-side. Create missing accounts in the Render Shell with `python -m app.bootstrap`. If an existing account's password is mismatched, `python -m app.bootstrap --reset-existing` explicitly resets only the accounts entered in that run; without that flag, existing passwords remain unchanged.

## Local API development

Use Python 3.12+. In a virtual environment, run `pip install -e .`, configure a unique `JWT_SECRET` (32+ characters) and a local `DATABASE_URL`, then run `uvicorn app.main:app --reload --host 127.0.0.1 --port 8000`.

## Data safety

Startup creates new workbench tables and retains compatible organizations, users and audit rows. It does not remove the old manufacturing tables. Inventory and back up the Render database before any legacy cleanup; this repository does not run destructive database migrations automatically. The Blueprint still references the previous persistent disk until its contents are inventoried; this app no longer stores uploads there.

Evaluation runs require locked acceptance criteria and frozen suites. Agent tools are restricted to per-case fixture reads. No seeded clients, benchmark scores or fabricated runs are included.
