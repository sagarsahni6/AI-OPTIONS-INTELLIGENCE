from __future__ import annotations

import time
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from app.api.v1.router import api_v1_router
from app.core.config import get_settings
from app.core.exceptions import AppError
from app.core.logging import configure_logging, correlation_id_ctx, get_logger, user_id_ctx
from app.core.security import SlidingWindowRateLimiter
from app.database.redis_client import close_redis, get_redis
from app.database.session import get_engine
from app.monitoring.metrics import http_request_duration_seconds, http_requests_total
from app.websocket.hub import router as ws_router

logger = get_logger(__name__)
_fallback_limiter = SlidingWindowRateLimiter(redis_client=None)


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncGenerator[None, None]:
    settings = get_settings()
    configure_logging(settings.log_level)
    logger.info(
        "application_starting",
        app_name=settings.app_name,
        environment=settings.environment,
        trading_mode=settings.trading_mode.value,
        live_execution_enabled=settings.live_execution_enabled,
    )
    get_engine()
    await get_redis()
    yield
    await close_redis()
    logger.info("application_stopped")


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(
        title=settings.app_name,
        version=settings.app_version,
        docs_url="/docs",
        redoc_url="/redoc",
        openapi_url="/openapi.json",
        lifespan=lifespan,
    )

    @app.middleware("http")
    async def security_observability_middleware(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        corr_id = request.headers.get("X-Correlation-ID") or str(uuid.uuid4())
        corr_token = correlation_id_ctx.set(corr_id)
        user_token = user_id_ctx.set(None)
        started = time.perf_counter()

        # Rate limiting (skip CORS preflights; restrict strict bucket to credential/MFA endpoints)
        is_auth_path = request.url.path.startswith("/api/v1/auth/")
        is_sensitive_auth = request.url.path in {
            "/api/v1/auth/login",
            "/api/v1/auth/refresh",
            "/api/v1/auth/bootstrap",
            "/api/v1/auth/mfa/verify",
            "/api/v1/auth/mfa/setup",
        }
        if request.method != "OPTIONS" and settings.environment != "test":
            client_ip = request.client.host if request.client else "unknown"
            limit = settings.auth_rate_limit_per_minute if is_sensitive_auth else settings.rate_limit_per_minute
            redis = await get_redis()
            limiter = SlidingWindowRateLimiter(redis_client=redis) if redis else _fallback_limiter
            allowed = await limiter.is_allowed(f"{client_ip}:{is_sensitive_auth}", limit=limit)
            if not allowed:
                correlation_id_ctx.reset(corr_token)
                user_id_ctx.reset(user_token)
                return JSONResponse(
                    status_code=429,
                    content={
                        "error": {
                            "code": "RATE_LIMITED",
                            "message": "Too many requests",
                            "correlation_id": corr_id,
                        }
                    },
                    headers={"X-Correlation-ID": corr_id},
                )

        try:
            response = await call_next(request)
        finally:
            elapsed = time.perf_counter() - started
            correlation_id_ctx.reset(corr_token)
            user_id_ctx.reset(user_token)

        response.headers["X-Correlation-ID"] = corr_id
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"
        if is_auth_path:
            response.headers["Cache-Control"] = "no-store"
        if settings.environment == "production":
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"

        http_requests_total.labels(request.method, request.url.path, str(response.status_code)).inc()
        http_request_duration_seconds.labels(request.method, request.url.path).observe(elapsed)
        return response

    # Register CORSMiddleware AFTER http middleware so CORS headers apply outermost even on 429/500 responses.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origin_list,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "X-Correlation-ID", "X-CSRF-Token"],
    )

    @app.exception_handler(AppError)
    async def app_error_handler(_request: Request, exc: AppError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "error": {
                    "code": exc.code,
                    "message": exc.message,
                    "details": exc.details,
                    "correlation_id": correlation_id_ctx.get(),
                }
            },
        )

    @app.exception_handler(Exception)
    async def unhandled_error_handler(_request: Request, exc: Exception) -> JSONResponse:
        logger.exception("unhandled_exception", error_type=type(exc).__name__)
        return JSONResponse(
            status_code=500,
            content={
                "error": {
                    "code": "INTERNAL_SERVER_ERROR",
                    "message": "An unexpected internal error occurred.",
                    "correlation_id": correlation_id_ctx.get(),
                }
            },
        )

    @app.get("/metrics", include_in_schema=False)
    async def metrics() -> PlainTextResponse:
        return PlainTextResponse(generate_latest().decode("utf-8"), media_type=CONTENT_TYPE_LATEST)

    app.include_router(api_v1_router)
    app.include_router(ws_router)
    return app


app = create_app()
