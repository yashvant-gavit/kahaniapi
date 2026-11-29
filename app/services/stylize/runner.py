from uuid import UUID

from app.core.config import get_settings
from app.services import jobrunner
from app.services.stylize.pipeline import run_job


async def start(job_id: UUID) -> str:
    return await jobrunner.start("job_stylize", run_job, job_id, get_settings().stylize_runner)
