from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from sqlalchemy.exc import TimeoutError as SQLAlchemyTimeoutError
from starlette.exceptions import HTTPException as StarletteHTTPException

from .api.router import api_router
from .bootstrap import bootstrap
from .config import Settings, get_settings
from .db import make_engine, make_session_factory
from .gateway import router as gateway_router
from .services.notifications import NotificationDispatcher
from .services.otlp_grpc import OtlpGrpcServer
from .services.rbac import rbac_middleware
from .services.retention import RetentionWorker
from .services.telemetry_export import OtlpExporter
from .services.upstream_http import close_upstream_clients

logger = logging.getLogger("modelguard")


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    engine = make_engine(settings)
    factory = make_session_factory(engine, settings)

    info = bootstrap(engine, factory, settings)
    key_file = settings.data_dir / "gateway_key.txt"
    if info.get("bootstrap_key_created") and key_file.exists():
        logger.warning("Created bootstrap gateway key at %s", key_file)
    logger.info(
        "ModelGuard ready: %s providers, %s datasets, db=%s",
        info.get("providers"),
        info.get("datasets"),
        settings.resolved_database_url,
    )

    dispatcher = NotificationDispatcher(factory, settings)
    exporter = OtlpExporter(factory, settings)
    grpc_receiver = OtlpGrpcServer(factory, settings)
    retention_worker = RetentionWorker(factory, settings)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        await grpc_receiver.start()
        if settings.embedded_worker_enabled:
            dispatcher.start()
            exporter.start()
            retention_worker.start()
        try:
            yield
        finally:
            if settings.embedded_worker_enabled:
                await retention_worker.stop()
                await exporter.stop()
                await dispatcher.stop()
            await grpc_receiver.stop()
            await close_upstream_clients()

    app = FastAPI(
        title=settings.app_name,
        version=settings.version,
        description="LLM observability, evaluation, security probing and runtime audit.",
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.engine = engine
    app.state.session_factory = factory
    app.state.notification_dispatcher = dispatcher
    app.state.otlp_exporter = exporter
    app.state.otlp_grpc_server = grpc_receiver
    app.state.retention_worker = retention_worker

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origin_list,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=[
            "X-ModelGuard-Trace-Id",
            "X-ModelGuard-Provider",
            "X-ModelGuard-Model",
            "X-ModelGuard-Prompt-Version",
            "X-ModelGuard-Prompt-Variant",
        ],
    )

    @app.middleware("http")
    async def security_headers(request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        return response

    @app.middleware("http")
    async def enforce_rbac(request, call_next):
        return await rbac_middleware(request, call_next, settings=settings, factory=factory)

    @app.exception_handler(SQLAlchemyTimeoutError)
    async def database_pool_timeout_handler(request: Request, exc: SQLAlchemyTimeoutError):
        headers = {"Retry-After": "1"}
        if request.url.path.startswith("/v1/"):
            return JSONResponse(
                status_code=503,
                content={
                    "error": {
                        "message": "Database connection pool exhausted; retry shortly.",
                        "type": "service_unavailable",
                    }
                },
                headers=headers,
            )
        return JSONResponse(
            status_code=503,
            content={"detail": "Database connection pool exhausted; retry shortly."},
            headers=headers,
        )

    @app.exception_handler(StarletteHTTPException)
    async def gateway_http_exception_handler(request: Request, exc: StarletteHTTPException):
        if request.url.path.startswith("/v1/"):
            detail = exc.detail if isinstance(exc.detail, str) else str(exc.detail)
            error_type = {
                400: "invalid_request_error",
                401: "authentication_error",
                403: "permission_error",
                404: "not_found_error",
                409: "conflict_error",
                422: "invalid_request_error",
                429: "rate_limit_error",
                503: "service_unavailable",
            }.get(exc.status_code, "api_error")
            return JSONResponse(
                status_code=exc.status_code,
                content={
                    "error": {"message": detail, "type": error_type, "code": exc.status_code},
                    # Keep the legacy field for existing clients and diagnostics.
                    "detail": detail,
                },
                headers=exc.headers,
            )
        return await http_exception_handler(request, exc)

    app.include_router(api_router)
    app.include_router(gateway_router)

    dist: Path = settings.frontend_dist

    @app.get("/", include_in_schema=False)
    def root():
        index = dist / "index.html"
        if index.exists():
            return FileResponse(index)
        return JSONResponse(
            {
                "app": settings.app_name,
                "version": settings.version,
                "message": "Frontend is not built. Run `npm install && npm run build` in frontend/.",
                "docs": "/docs",
                "health": "/api/health",
            }
        )

    @app.get("/{full_path:path}", include_in_schema=False)
    def spa_fallback(full_path: str):
        if full_path.startswith(("api/", "v1/")):
            raise HTTPException(status_code=404, detail="Not found")
        if dist.exists():
            candidate = (dist / full_path).resolve()
            try:
                candidate.relative_to(dist.resolve())
            except ValueError:
                candidate = None
            if candidate and candidate.is_file():
                return FileResponse(candidate)
            index = dist / "index.html"
            if index.exists():
                return FileResponse(index)
        return JSONResponse(
            {
                "app": settings.app_name,
                "message": "Frontend is not built. Run `npm install && npm run build` in frontend/.",
                "docs": "/docs",
            }
        )

    return app


app = create_app()
