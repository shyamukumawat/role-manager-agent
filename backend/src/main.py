"""API entrypoint:  uvicorn src.main:app

Routers are discovered from feature modules (see src/db/registry.py), all under /api/v1.
"""

import logging

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from sqlalchemy import text

from src.common.errors import register_error_handlers
from src.db.registry import api_modules, import_all_models
from src.db.session import get_engine

API_PREFIX = "/api/v1"


def create_app() -> FastAPI:
    logging.basicConfig(level=logging.INFO)
    import_all_models()
    app = FastAPI(
        title="rolemgr",
        version="0.1.0",
        description="Governed access-management agent (AWS first).",
        docs_url="/docs",
        openapi_url="/openapi.json",
    )
    register_error_handlers(app)

    @app.get("/healthz", tags=["health"])
    def healthz() -> dict:
        return {"status": "ok"}

    @app.get("/readyz", tags=["health"])
    def readyz() -> JSONResponse:
        try:
            with get_engine().connect() as conn:
                conn.execute(text("SELECT 1"))
        except Exception:  # noqa: BLE001
            return JSONResponse({"status": "unavailable", "database": "error"}, 503)
        return JSONResponse({"status": "ok", "database": "ok"})

    for module in api_modules():
        app.include_router(module.router, prefix=API_PREFIX)
    return app


app = create_app()
