"""Hourly retention task: expired preview/unconfirmed-upload assets and files
of projects soft-deleted more than 7 days ago."""

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app.db import SessionMaker
from app.models import Asset, BlockVariant, Project, ProjectBlock, RenderJob
from app.services import storage

log = logging.getLogger("aivoice.cleanup")

INTERVAL_SEC = 3600
DELETED_PROJECT_TTL = timedelta(days=7)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def run_once() -> None:
    async with SessionMaker() as db:
        now = _utcnow()

        expired_assets = list(
            (
                await db.execute(
                    select(Asset).where(Asset.expires_at.is_not(None), Asset.expires_at < now)
                )
            ).scalars()
        )
        for asset in expired_assets:
            storage.delete_file(asset.storage_path)
            await db.delete(asset)

        dead_projects = list(
            (
                await db.execute(
                    select(Project).where(
                        Project.deleted_at.is_not(None),
                        Project.deleted_at < now - DELETED_PROJECT_TTL,
                    )
                )
            ).scalars()
        )
        for project in dead_projects:
            assets = (
                await db.execute(select(Asset).where(Asset.project_id == project.id))
            ).scalars()
            for asset in assets:
                storage.delete_file(asset.storage_path)
                await db.delete(asset)
            block_ids = select(ProjectBlock.id).where(ProjectBlock.project_id == project.id)
            for variant in (
                await db.execute(select(BlockVariant).where(BlockVariant.block_id.in_(block_ids)))
            ).scalars():
                await db.delete(variant)
            for block in (
                await db.execute(select(ProjectBlock).where(ProjectBlock.project_id == project.id))
            ).scalars():
                await db.delete(block)
            for job in (
                await db.execute(select(RenderJob).where(RenderJob.project_id == project.id))
            ).scalars():
                await db.delete(job)
            await db.delete(project)

        await db.commit()
        if expired_assets or dead_projects:
            log.info("cleanup: %s assets, %s projects", len(expired_assets), len(dead_projects))


async def cleanup_loop() -> None:
    while True:
        try:
            await run_once()
        except Exception:
            log.exception("cleanup failed")
        await asyncio.sleep(INTERVAL_SEC)
