import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.cleanup import cleanup_loop
from app.config import settings
from app.db import create_tables
from app.errors import register_error_handlers
from app.routers import (
    admin,
    assets,
    auth,
    billing,
    blocks,
    cloudpayments,
    crm_admin,
    jobs,
    me,
    media,
    projects,
    pronunciation,
    translate,
    tts,
    voices,
    webhooks,
)
from app.seed import seed_voices
from app.services import jobs as jobs_service
from app.services import provider_costs

logging.basicConfig(level=logging.INFO)


@asynccontextmanager
async def lifespan(app: FastAPI):
    await create_tables()
    await seed_voices()
    await jobs_service.start_workers()
    cleanup_task = asyncio.create_task(cleanup_loop())
    reconcile_task = asyncio.create_task(provider_costs.reconcile_loop())
    yield
    reconcile_task.cancel()
    cleanup_task.cancel()
    await jobs_service.stop_workers()


app = FastAPI(
    title=settings.app_name,
    version="1.0.0",
    lifespan=lifespan,
    docs_url="/docs",
    openapi_url="/openapi.json",
)
register_error_handlers(app)

for router in (
    auth.router,
    me.router,
    voices.router,
    projects.router,
    blocks.router,
    tts.router,
    media.router,
    translate.router,
    pronunciation.router,
    jobs.router,
    assets.router,
    billing.router,
    webhooks.router,
    webhooks.billing_router,
    cloudpayments.router,
    admin.router,
    crm_admin.router,
):
    app.include_router(router, prefix=settings.api_prefix)


@app.get("/health", include_in_schema=False)
@app.get("/healthz", include_in_schema=False)
async def health():
    return {"status": "ok"}
