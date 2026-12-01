"""FastAPI application factory and middleware configuration for RECALL."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from starlette.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles

from api.routes import (
    capture_router,
    conflicts_router,
    context_router,
    health_router,
    instructions_router,
    memories_router,
    projects_router,
    sessions_router,
    stats_router,
)
from recall_core.memory_manager import MemoryManager


def create_app(memory_manager: MemoryManager | None = None) -> FastAPI:
    """Build and configure the FastAPI application bound to a RECALL MemoryManager.

    Args:
        memory_manager: Optional explicitly constructed MemoryManager instance.
            If None, dependencies fall back to singleton application state or
            lazy instantiation via `api.dependencies.get_manager`.

    Returns:
        FastAPI: Fully configured ASGI application with CORS middleware, state,
        all modular routers mounted, and production frontend served at root.
    """
    @asynccontextmanager
    async def lifespan(application: FastAPI):
        try:
            yield
        finally:
            if getattr(application.state, "_owns_memory_manager", False):
                owned = getattr(application.state, "memory_manager", None)
                if owned is not None:
                    close_fn = getattr(owned, "close", None)
                    if callable(close_fn):
                        close_fn()
                application.state.memory_manager = None
                application.state._owns_memory_manager = False

    app = FastAPI(title="RECALL HTTP API", version="1.2.0", lifespan=lifespan)

    cors_origins = [
        origin.strip()
        for origin in os.getenv("RECALL_CORS_ORIGINS", "").split(",")
        if origin.strip()
    ]
    if not cors_origins:
        cors_origins = [
            "http://localhost:5173",
            "http://127.0.0.1:5173",
            "http://localhost:5174",
            "http://127.0.0.1:5174",
            "http://localhost:3000",
            "http://127.0.0.1:3000",
        ]

    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Content-Type"],
    )

    app.state.memory_manager = memory_manager
    app.state._owns_memory_manager = False

    # Register modular API routers (mounted at root and with /api prefix for proxy compatibility)
    routers = [
        health_router,
        projects_router,
        memories_router,
        sessions_router,
        instructions_router,
        conflicts_router,
        stats_router,
        context_router,
        capture_router,
    ]
    for router in routers:
        app.include_router(router)
        app.include_router(router, prefix="/api")

    # Mount pre-built production frontend if available
    frontend_dist = Path(__file__).resolve().parent.parent / "frontend" / "dist"
    index_html_path = frontend_dist / "index.html"
    if frontend_dist.is_dir() and index_html_path.is_file():
        assets_dir = frontend_dist / "assets"
        if assets_dir.is_dir():
            app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="frontend_assets")

        _no_store_headers = {
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
            "Expires": "0",
        }

        def _serve_index_html() -> HTMLResponse:
            return HTMLResponse(
                content=index_html_path.read_text(encoding="utf-8"),
                headers=_no_store_headers,
            )

        @app.middleware("http")
        async def spa_html_navigation_middleware(request: Request, call_next):
            if request.method == "GET":
                path = request.url.path
                accept = request.headers.get("accept", "")
                is_api_or_docs = (
                    path == "/api"
                    or path.startswith("/api/")
                    or path in {"/docs", "/redoc", "/openapi.json"}
                    or path.startswith("/docs/")
                    or path.startswith("/assets/")
                )
                if not is_api_or_docs and "text/html" in accept:
                    rel = path.lstrip("/")
                    if rel:
                        candidate = (frontend_dist / rel).resolve()
                        if candidate.is_file() and str(candidate).startswith(str(frontend_dist.resolve())):
                            return FileResponse(str(candidate))
                    return _serve_index_html()
            return await call_next(request)

        @app.get("/", include_in_schema=False)
        async def serve_root():
            return _serve_index_html()

        @app.get("/{full_path:path}", include_in_schema=False)
        async def serve_spa(full_path: str):
            if full_path.startswith("api/") or full_path == "api":
                raise HTTPException(status_code=404, detail="API route not found")
            if full_path:
                candidate = (frontend_dist / full_path).resolve()
                if candidate.is_file() and str(candidate).startswith(str(frontend_dist.resolve())):
                    return FileResponse(str(candidate))
            return _serve_index_html()

    return app


app = create_app()

