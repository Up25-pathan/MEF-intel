# SINAMONT Applied AI Workbench API

Backend-only FastAPI service for SINAMONT's internal Forward Deployed Engineering delivery and evaluation workbench. The React frontend remains local and calls this API; frontend files are intentionally excluded from this repository.

## Render deployment

This backend repository is connected to Render for API deployment. Render builds the Dockerfile remotely; Docker does not need to be installed on the developer's computer. Keep `CORS_ORIGINS` set to `http://localhost:5173,http://127.0.0.1:5173` for the local UI. Health is `/health`, API routes are under `/api/v1`, and OpenAPI is `/docs`.

Set `JWT_SECRET` (Render's generated value is suitable) and `DATABASE_URL`. Add `OPENAI_API_KEY` and/or `ANTHROPIC_API_KEY` to the Render service only if that provider will run evaluations. Provider keys remain server-side.

### One-time account setup without Shell

For a Render Free service, accounts can be created during API startup using the service's **Environment** settings. Add these variables in the Render dashboard, then choose **Save and deploy**:

| Key | Value |
| --- | --- |
| `SINAMONT_BOOTSTRAP_ID` | A unique label, for example `sinamont-initial-accounts-2026-12` |
| `SINAMONT_BOOTSTRAP_ORG` | `SINAMONT org` |
| `SINAMONT_BOOTSTRAP_ADMIN_EMAIL` | `umar@sinamont.com` |
| `SINAMONT_BOOTSTRAP_ADMIN_NAME` | `Umar` |
| `SINAMONT_BOOTSTRAP_ADMIN_PASSWORD` | A new password of at least 12 characters |
| `SINAMONT_BOOTSTRAP_SECOND_EMAIL` | `khalid@sinamont.com` |
| `SINAMONT_BOOTSTRAP_SECOND_NAME` | `Khalid` |
| `SINAMONT_BOOTSTRAP_SECOND_ROLE` | `SME Reviewer` |
| `SINAMONT_BOOTSTRAP_SECOND_PASSWORD` | A new password of at least 12 characters |
| `SINAMONT_BOOTSTRAP_RESET_EXISTING` | `true` to reset existing matching accounts |

The service creates or updates these accounts once per bootstrap ID, stores only password hashes, and records a non-secret completion marker in the database. After the deployment becomes healthy, remove all `SINAMONT_BOOTSTRAP_*` variables from Render and save; the completion marker prevents the setup from running again. Keep `JWT_SECRET` and `DATABASE_URL` unchanged. Changing the bootstrap ID intentionally starts a new setup operation.

## Local API development

Use Python 3.12+. In a virtual environment, run `pip install -e .`, configure a unique `JWT_SECRET` (32+ characters) and a local `DATABASE_URL`, run `alembic upgrade head`, then run `uvicorn app.main:app --reload --host 127.0.0.1 --port 8000`.

## Data safety

The container runs `alembic upgrade head` before starting the API. The initial migration creates missing workbench tables without dropping existing tables or changing existing columns, so compatible organizations, users, audit rows, and legacy manufacturing tables remain intact. Back up and inventory the Render database before any legacy cleanup. Future schema changes must be added as reviewed Alembic revisions; do not edit an already-applied revision.

Evaluation runs require locked acceptance criteria and frozen suites. Agent tools are restricted to per-case fixture reads. No seeded clients, benchmark scores or fabricated runs are included.

Evaluation run comparison is available at GET /api/v1/runs/compare?run_ids=... and requires 2–4 runs from the same frozen suite version. Comparison is organization-scoped and reports overall and per-case metrics without merging run evidence.
