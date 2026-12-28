import logging
import re
import time
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware

import app.models  # noqa: F401  # register every SQLAlchemy model/mapper at startup
from app.core.config import get_settings
from app.core.database import async_session_factory
from app.core.exceptions import (
    DomainException,
    domain_exception_handler,
    http_exception_handler,
    request_validation_exception_handler,
    unhandled_exception_handler,
)
from app.core.logging import (
    configure_logging,
    is_queue_listener_active,
    request_id_var,
    shutdown_logging,
)
from app.core.redis import close_redis, init_redis
from app.core.rls import verify_rls_enforcement
from app.core.security import get_client_ip, get_jwks, get_request_host
from app.modules.academic_structure.router import class_groups_router, dashboard_router
from app.modules.academic_structure.router import router as structure_router
from app.modules.assessments.router import router as assessments_router
from app.modules.audit.router import router as audit_router
from app.modules.common.models import generate_uuid7
from app.modules.computation.router import router as computation_router
from app.modules.distribution.router import (
    publication_distribution_router,
    results_router,
    webhooks_router,
)
from app.modules.finances.router import router as finances_router
from app.modules.identity.router import router as identity_router
from app.modules.identity.seed import seed_system_permissions
from app.modules.publication.router import router as publication_router
from app.modules.students.router import router as students_router
from app.modules.subjects.router import (
    class_subjects_router,
    enrollment_registrations_router,
)
from app.modules.subjects.router import router as subjects_router
from app.modules.timetable.router import router as timetable_router

settings = get_settings()
logger = logging.getLogger(__name__)

_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_SKIP_ACCESS_LOG_PATHS = frozenset(
    {"/api/v1/health", "/", "/docs", "/redoc", "/openapi.json", "/favicon.ico"}
)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    if not is_queue_listener_active():
        configure_logging(role="api")

    # Production must never run with a role that bypasses Row-Level Security.
    if settings.ENVIRONMENT not in ("development", "testing", "test"):
        async with async_session_factory() as session:
            await verify_rls_enforcement(session)

    await init_redis()

    # Startup: Seed system permissions if database is reachable
    try:
        async with async_session_factory() as session:
            await seed_system_permissions(session)
    except Exception:
        if settings.ENVIRONMENT not in ("testing", "test"):
            logger.warning("System permission seeding skipped", exc_info=True)

    try:
        yield
    finally:
        await close_redis()
        shutdown_logging()


def create_app() -> FastAPI:
    configure_logging(role="api")
    app = FastAPI(
        title=settings.APP_NAME,
        version="1.0.0",
        openapi_url="/openapi.json",
        docs_url="/docs",
        redoc_url="/redoc",
        lifespan=lifespan,
    )

    # CORS
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.CORS_ORIGINS,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def request_logging_middleware(request: Request, call_next):
        incoming_id = request.headers.get("X-Request-ID", "").strip()
        request_id = incoming_id if _REQUEST_ID_RE.fullmatch(incoming_id) else str(generate_uuid7())
        token = request_id_var.set(request_id)
        start = time.perf_counter()
        status_code = 500
        try:
            response = await call_next(request)
            status_code = response.status_code
            response.headers["X-Request-ID"] = request_id
            return response
        finally:
            duration_ms = round((time.perf_counter() - start) * 1000, 2)
            path = str(request.url.path)
            if path not in _SKIP_ACCESS_LOG_PATHS or status_code >= 500:
                log_level = (
                    logging.ERROR
                    if status_code >= 500
                    else (logging.WARNING if status_code >= 400 else logging.INFO)
                )
                logger.log(
                    log_level,
                    "%s %s -> %s (%.2fms)",
                    request.method,
                    path,
                    status_code,
                    duration_ms,
                    extra={
                        "method": request.method,
                        "path": path,
                        "status_code": status_code,
                        "duration_ms": duration_ms,
                        "client_ip": get_client_ip(request),
                    },
                )
            request_id_var.reset(token)

    # Exception Handlers
    app.add_exception_handler(DomainException, domain_exception_handler)
    app.add_exception_handler(HTTPException, http_exception_handler)
    app.add_exception_handler(RequestValidationError, request_validation_exception_handler)
    app.add_exception_handler(Exception, unhandled_exception_handler)

    # Mount API Routers
    app.include_router(identity_router, prefix="/api/v1")
    app.include_router(structure_router, prefix="/api/v1")
    app.include_router(class_groups_router, prefix="/api/v1")
    app.include_router(dashboard_router, prefix="/api/v1")
    app.include_router(students_router, prefix="/api/v1")
    app.include_router(subjects_router, prefix="/api/v1")
    app.include_router(class_subjects_router, prefix="/api/v1")
    app.include_router(enrollment_registrations_router, prefix="/api/v1")
    app.include_router(assessments_router, prefix="/api/v1")
    app.include_router(computation_router, prefix="/api/v1")
    app.include_router(publication_router, prefix="/api/v1")
    app.include_router(publication_distribution_router, prefix="/api/v1")
    app.include_router(results_router, prefix="/api/v1")
    app.include_router(webhooks_router, prefix="/api/v1")
    app.include_router(audit_router, prefix="/api/v1")
    app.include_router(timetable_router, prefix="/api/v1")
    app.include_router(finances_router, prefix="/api/v1")

    # Healthcheck
    @app.get("/api/v1/health", tags=["System"])
    async def health_check():
        return {
            "success": True,
            "data": {
                "status": "healthy",
                "app": settings.APP_NAME,
                "environment": settings.ENVIRONMENT,
            },
        }

    @app.get("/.well-known/jwks.json", include_in_schema=False)
    async def jwks_endpoint():
        return get_jwks()

    @app.get("/.well-known/olive-domain-check", include_in_schema=False)
    async def domain_check_endpoint(request: Request):
        host = get_request_host(request)
        if not host:
            return Response(status_code=404)
        from sqlalchemy import select

        from app.modules.identity.models import SchoolDomain

        async with async_session_factory() as session:
            token = (
                await session.execute(
                    select(SchoolDomain.verification_token).where(
                        SchoolDomain.domain == host,
                        SchoolDomain.deleted_at.is_(None),
                    )
                )
            ).scalar_one_or_none()
        if not token:
            return Response(status_code=404)
        return Response(content=token, media_type="text/plain")

    @app.get("/", tags=["System"])
    async def root():
        return {
            "success": True,
            "data": {"message": f"Welcome to {settings.APP_NAME} API", "docs": "/docs"},
        }

    return app


app = create_app()
