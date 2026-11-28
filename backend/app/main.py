"""FastAPI application entry point for SentinelLite."""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import logging
import os

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
import httpx
from sqlalchemy import select

from app.core.config import settings
from app.core.database import engine, Base, async_session
from app.api.router import api_router

logger = logging.getLogger(__name__)

# Keep-alive status tracker for Render zero-sleep monitoring
_keep_alive_stats = {
    "enabled": settings.KEEP_ALIVE_ENABLED,
    "interval_seconds": settings.KEEP_ALIVE_INTERVAL_SECONDS,
    "target_url": None,
    "ping_count": 0,
    "last_ping_utc": None,
    "last_status_code": None,
    "last_error": None,
}


async def _keep_alive_worker() -> None:
    """Periodically ping public health endpoint to prevent Render free-tier spin down."""
    if not settings.KEEP_ALIVE_ENABLED:
        logger.info("[KeepAlive] Disabled by configuration.")
        return

    # Wait 45 seconds after initial boot before beginning keepalive loop
    await asyncio.sleep(45)

    while True:
        try:
            target_url = (
                os.getenv("RENDER_EXTERNAL_URL", "").strip()
                or os.getenv("BACKEND_URL", "").strip()
                or settings.RENDER_EXTERNAL_URL.strip()
            )
            _keep_alive_stats["target_url"] = target_url or "auto-detected-or-waiting"

            if target_url:
                ping_url = f"{target_url.rstrip('/')}/health"
                async with httpx.AsyncClient(timeout=15.0) as client:
                    resp = await client.get(ping_url)
                    _keep_alive_stats["ping_count"] += 1
                    _keep_alive_stats["last_ping_utc"] = datetime.now(timezone.utc).isoformat()
                    _keep_alive_stats["last_status_code"] = resp.status_code
                    _keep_alive_stats["last_error"] = None
                    logger.info(f"[KeepAlive] Self-ping to {ping_url} returned HTTP {resp.status_code} (total pings: {_keep_alive_stats['ping_count']})")
            else:
                logger.debug("[KeepAlive] No external URL detected; awaiting deployment environment.")
        except asyncio.CancelledError:
            logger.info("[KeepAlive] Task cancelled during shutdown.")
            break
        except Exception as exc:
            _keep_alive_stats["last_error"] = str(exc)
            logger.warning(f"[KeepAlive] Ping encountered error: {exc}")

        await asyncio.sleep(max(60, settings.KEEP_ALIVE_INTERVAL_SECONDS))


async def _retention_worker() -> None:
    """Periodically execute 7-day log retention policy in the background.

    Automatically deletes benign ('good') telemetry logs older than 7 days,
    while strictly preserving all critical & suspicious attack logs.
    """
    if not settings.AUTO_RETENTION_CLEANUP_ENABLED:
        logger.info("[Retention] Auto-retention policy disabled.")
        return

    # Wait 60s after startup before first retention check
    await asyncio.sleep(60)

    while True:
        try:
            from app.services.event_service import EventService
            from app.core.database import async_session

            async with async_session() as session:
                res = await EventService.run_retention_cleanup(
                    session,
                    retention_days=settings.LOG_RETENTION_DAYS,
                )
                logger.info(
                    f"[Retention] 7-Day Retention Cycle: Purged {res['benign_events_deleted']} benign logs, "
                    f"preserved {res['critical_events_preserved']} critical/suspicious logs."
                )
        except asyncio.CancelledError:
            logger.info("[Retention] Worker cancelled during shutdown.")
            break
        except Exception as exc:
            logger.warning(f"[Retention] Cleanup cycle encountered error: {exc}")

        await asyncio.sleep(max(300, settings.RETENTION_CHECK_INTERVAL_SECONDS))


async def _seed_default_users() -> None:
    """Create default admin and analyst users on first startup if they don't exist."""
    from app.models.user import User, UserRole
    from app.core.security import get_password_hash

    seed_users = [
        {
            "email": "admin@sentinellite.io",
            "full_name": "Security Admin",
            "password": "AdminPass123!",
            "role": UserRole.admin,
        },
        {
            "email": "analyst@sentinellite.io",
            "full_name": "SOC Analyst",
            "password": "AnalystPass123!",
            "role": UserRole.analyst,
        },
    ]

    async with async_session() as session:
        for u in seed_users:
            existing = (await session.execute(select(User).where(User.email == u["email"]))).scalar_one_or_none()
            if not existing:
                user = User(
                    email=u["email"],
                    full_name=u["full_name"],
                    hashed_password=get_password_hash(u["password"]),
                    role=u["role"],
                    is_active=True,
                )
                session.add(user)
                logger.info(f"[Seed] Created default user: {u['email']}")
        await session.commit()


@asynccontextmanager
async def lifespan(application: FastAPI):
    """Application lifespan: create tables, seed default users, load active blocklist, and run workers."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    await _seed_default_users()

    from app.api.v1.defense import sync_blocklist_cache_from_db
    await sync_blocklist_cache_from_db()

    keepalive_task = None
    if settings.KEEP_ALIVE_ENABLED:
        keepalive_task = asyncio.create_task(_keep_alive_worker())

    retention_task = None
    if settings.AUTO_RETENTION_CLEANUP_ENABLED:
        retention_task = asyncio.create_task(_retention_worker())

    yield

    if keepalive_task:
        keepalive_task.cancel()
        try:
            await keepalive_task
        except asyncio.CancelledError:
            pass

    if retention_task:
        retention_task.cancel()
        try:
            await retention_task
        except asyncio.CancelledError:
            pass

    await engine.dispose()


app = FastAPI(
    title=settings.PROJECT_NAME,
    description="AI-driven security operations platform",
    version="0.1.0",
    lifespan=lifespan,
)

# Active Defense Perimeter Enforcement Middleware (executes before CORS/routes)
@app.middleware("http")
async def active_defense_perimeter_middleware(request: Request, call_next):
    """Enforce active DB-backed IP blocklist rules with HTTP 403 DROP and real hit counting."""
    path = request.url.path
    # Never block health checks or defense management routes so admins cannot lock themselves out
    if path in ("/", "/health", "/api/v1/health") or path.startswith("/api/v1/defense"):
        return await call_next(request)

    from app.api.v1.defense import ACTIVE_BLOCKED_IPS, record_blocked_hit

    # Determine client IP: allow loopback/ASGI probe header for verified enforcement testing,
    # otherwise inspect X-Forwarded-For / direct client socket host.
    client_host = request.client.host if request.client else ""
    probe_ip = request.headers.get("X-Sentinel-Probe-IP", "").strip()
    if probe_ip and client_host in ("", "127.0.0.1", "::1", "testclient"):
        effective_ip = probe_ip
    else:
        xff = request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
        effective_ip = xff or client_host

    if effective_ip and effective_ip in ACTIVE_BLOCKED_IPS:
        await record_blocked_hit(effective_ip)
        return JSONResponse(
            status_code=403,
            content={
                "error": "Access Denied by SentinelLite Active Defense",
                "blocked_ip": effective_ip,
                "reason": "Source IP is contained on the active perimeter blocklist.",
            },
        )

    return await call_next(request)


# CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins_list,
    allow_origin_regex=r"^https://.*\.vercel\.app$|^https?://(localhost|127\.0\.0\.1)(:[0-9]+)?$",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Include API routers
app.include_router(api_router, prefix="/api")


@app.get("/", tags=["Root"])
async def root():
    """Root entry point with service metadata and documentation links."""
    return {
        "project": settings.PROJECT_NAME,
        "status": "online",
        "description": "AI-driven Security Operations Center (AI-SOC) API",
        "version": "0.1.0",
        "endpoints": {
            "docs": "/docs",
            "redoc": "/redoc",
            "health": "/health",
            "api_v1": "/api/v1",
        },
        "keep_alive": _keep_alive_stats,
    }


@app.get("/health", tags=["Health"])
@app.get("/api/v1/health", tags=["Health"])
async def health_check():
    """Health check endpoint with keepalive telemetry."""
    return {
        "status": "healthy",
        "project": settings.PROJECT_NAME,
        "keep_alive": _keep_alive_stats,
    }
