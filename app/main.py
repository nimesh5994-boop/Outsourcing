"""Application entry point: creates the FastAPI app and wires in the routes.

Everything else lives in packages: app/web (routes, pages, auth), app/pipeline (loading a job's data and the generate
steps), app/ingest, app/reconciliation, app/review, app/tax, app/workbook, app/integrations, app/storage and app/core.
See docs/ARCHITECTURE.md for how they fit together.
"""
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from app.web.errors import register_error_handlers
from app.web.routers import (
    accounts,
    admin,
    checks,
    clients,
    generate,
    jobs,
    practice_templates,
    practices,
    uploads,
    users,
    xero,
)
from app.web.templating import WEB_DIR

app = FastAPI(title="Working Paper Automation")
app.mount("/static", StaticFiles(directory=str(WEB_DIR / "static")), name="static")
register_error_handlers(app)

for module in (practices, accounts, admin, practice_templates, users, clients, jobs, uploads, checks, xero, generate):
    app.include_router(module.router)
