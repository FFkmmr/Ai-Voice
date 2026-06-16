from fastapi import APIRouter
from fastapi.responses import JSONResponse
from sqlalchemy import select

from app.deps import DB, CurrentUser
from app.errors import ApiError, not_found
from app.models import Asset, BlockVariant, ProjectBlock
from app.presenters import asset_out, job_accepted
from app.schemas import AssetExportRequest, AssetOutputResponse
from app.services import storage
from app.services import jobs as jobs_service

router = APIRouter(prefix="/assets", tags=["Assets"])

FORMAT_MIMES = {
    "mp3": {"audio/mpeg", "audio/mp3"},
    "wav": {"audio/wav", "audio/x-wav", "audio/wave"},
    "mp4": {"video/mp4"},
}


async def _get_owned_asset(db, user_id: str, asset_id: str) -> Asset:
    asset = await db.get(Asset, asset_id)
    if asset is None or asset.user_id != user_id:
        raise not_found("File")
    return asset


@router.post("/export")
async def export_asset(body: AssetExportRequest, db: DB, user: CurrentUser):
    """Same format -> 200 with a direct link; conversion needed -> 202 export job."""
    asset = await _get_owned_asset(db, user.id, body.asset_id)
    if not storage.exists(asset.storage_path):
        raise not_found("File")

    if body.format == "mp4" and asset.mime_type not in FORMAT_MIMES["mp4"]:
        raise ApiError(400, "FORMAT_NOT_AVAILABLE", "Video export is available only for dubbing videos")

    if asset.mime_type in FORMAT_MIMES[body.format]:
        url, expires = storage.download_url(asset)
        return JSONResponse(
            status_code=200,
            content={"download_url": url, "download_url_expires_at": expires.isoformat()},
        )

    job = await jobs_service.create_job(
        db,
        user_id=user.id,
        job_type="export",
        params={"asset_id": asset.id, "format": body.format},
        project_id=asset.project_id,
    )
    await db.commit()
    jobs_service.enqueue(job.id)
    accepted = await job_accepted(db, job)
    return JSONResponse(status_code=202, content=accepted.model_dump(mode="json"))


@router.get("/{asset_id}", response_model=AssetOutputResponse)
async def get_asset(asset_id: str, db: DB, user: CurrentUser):
    """Fresh signed URL on every call (TTL 1h) — re-request when expired."""
    asset = await _get_owned_asset(db, user.id, asset_id)
    if asset.status != "ready" or not storage.exists(asset.storage_path):
        raise not_found("File")
    return asset_out(asset)


@router.delete("/{asset_id}", status_code=204)
async def delete_asset(asset_id: str, db: DB, user: CurrentUser):
    asset = await _get_owned_asset(db, user.id, asset_id)
    in_use = (
        await db.execute(
            select(BlockVariant.id)
            .join(ProjectBlock, ProjectBlock.active_variant_id == BlockVariant.id)
            .where(BlockVariant.output_asset_id == asset.id)
            .limit(1)
        )
    ).scalar_one_or_none()
    if in_use:
        raise ApiError(409, "ASSET_IN_USE", "The file is in use by an active block variant")
    storage.delete_file(asset.storage_path)
    await db.delete(asset)
    await db.commit()
    return None
