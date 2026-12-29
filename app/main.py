from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import PlainTextResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api import auth_router, router, share_router
from app.config import get_settings
from app.db import get_db, init_db
from app.models import Document
from app.observability import configure_logging, init_sentry, render_metrics
from app.pipeline.ocr import tesseract_available
from app.security import RateLimitMiddleware, RequestIdMiddleware, SecurityHeadersMiddleware

settings = get_settings()
configure_logging(settings.log_format)
init_sentry(settings.sentry_dsn)


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="AI Document Intelligence API",
    version="1.0.0",
    description="Upload invoices, receipts, scans and spreadsheets; extract, validate, search and review them.",
    lifespan=lifespan,
)
app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(RateLimitMiddleware)
app.add_middleware(RequestIdMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[o.strip() for o in settings.cors_origins.split(",") if o.strip()],
    allow_credentials=True,
    allow_methods=["GET", "POST", "PATCH", "DELETE"],
    allow_headers=["Content-Type", "X-API-Key", "X-Request-ID", "Authorization"],
    expose_headers=["X-Request-ID"],
)
app.include_router(auth_router)
app.include_router(share_router)
app.include_router(router)


@app.get("/health", tags=["health"])
def health() -> dict:
    return {
        "status": "ok",
        "database": "postgresql" if settings.is_postgres else "sqlite",
        "storage": settings.storage_backend,
        "llm": settings.gemini_model if settings.llm_available else "disabled",
        "tesseract": tesseract_available(),
        "queue": "inline" if settings.celery_eager else "celery",
    }


@app.get("/metrics", tags=["health"], include_in_schema=False)
def metrics(db: Session = Depends(get_db)) -> PlainTextResponse:
    by_status = dict(db.execute(select(Document.status, func.count()).group_by(Document.status)).all())
    return PlainTextResponse(
        render_metrics(by_status),
        media_type="text/plain; version=0.0.4; charset=utf-8",
    )
