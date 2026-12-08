# SINAMONT API

Backend-only FastAPI service for SINAMONT Manufacturing Intelligence. The frontend is intentionally not included in this repository. Deploy this service on Render, then configure the frontend to call its public URL with `/api/v1`.

## Deploy on Render

This repository includes a `render.yaml` Blueprint for a public Docker web service, managed PostgreSQL, and a persistent evidence disk. In Render, choose **New → Blueprint**, select this repository, and deploy the Blueprint.

After the deploy completes:

1. Set `CORS_ORIGINS` on the web service to the exact public origin of the frontend (for example, `https://your-frontend.example`). Use comma-separated origins if the frontend has multiple legitimate domains.
2. Open the web service Shell and run `python -m app.bootstrap` to create the organization and Administrator. Choose the optional second account prompt to add another user during first-run setup.
3. Point the frontend's API URL at `https://<service>.onrender.com/api/v1` and rebuild/redeploy that frontend.

The Blueprint generates `JWT_SECRET` and connects `DATABASE_URL` to the managed database. Uploaded evidence is stored under `/var/data/uploads` on the persistent disk. Keep both services and the database in the same region. The disk requires a paid web service and keeps this service at one instance.

## Local development

Use Python 3.12+, create a virtual environment, then install this package with `pip install -e .`. Set `JWT_SECRET` to a unique secret with at least 32 characters and set `DATABASE_URL` (SQLite works for local development). Start the API with `uvicorn app.main:app --reload --host 127.0.0.1 --port 8000`. The health endpoint is `/health`; OpenAPI docs are at `/docs`.

## Repository contents

This repository contains only the API package, its container/deployment configuration, and this documentation. It contains no frontend assets, `.env` file, local database, uploaded evidence, or pre-populated operational records.
