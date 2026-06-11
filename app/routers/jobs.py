from fastapi import APIRouter

from app.deps import DB, CurrentUser
from app.errors import not_found
from app.models import RenderJob
from app.presenters import job_out
from app.schemas import JobResponse

router = APIRouter(prefix="/jobs", tags=["Jobs"])


@router.get("/{job_id}", response_model=JobResponse)
async def get_job(job_id: str, db: DB, user: CurrentUser):
    """Main polling endpoint. Failed jobs already had their credits refunded."""
    job = await db.get(RenderJob, job_id)
    if job is None or job.user_id != user.id:
        raise not_found("Задача")
    return await job_out(db, job)
