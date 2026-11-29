"""Starts a cartoon pipeline run (arq worker if Redis answers, else in this process)."""
from uuid import UUID

from app.core.config import get_settings
from app.services import jobrunner
from app.services.cartoon.pipeline import run_job


async def start(job_id: UUID) -> str:
    return await jobrunner.start("job_render_cartoon", run_job, job_id, get_settings().cartoon_runner)
