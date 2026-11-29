"""Start a long job on the arq worker when Redis answers, else as a task in this process. Shared by the cartoon and stylize features."""
import asyncio
import logging
from collections.abc import Awaitable, Callable
from uuid import UUID

from arq import create_pool
from arq.connections import RedisSettings

from app.core.config import get_settings

log = logging.getLogger(__name__)
_tasks: set[asyncio.Task] = set()


async def start(arq_function: str, run: Callable[[UUID], Awaitable[None]], job_id: UUID, mode: str) -> str:
    """mode: auto | arq | inprocess. Returns which runner took the job. With mode=arq a dead Redis raises (no silent fallback)."""
    if mode in ("auto", "arq"):
        try:
            dsn = RedisSettings.from_dsn(get_settings().redis_url)
            dsn.conn_retries, dsn.conn_timeout = 0, 2  # do not stall the request for seconds when Redis is simply not running
            pool = await create_pool(dsn)
            try:
                await pool.enqueue_job(arq_function, str(job_id))
            finally:
                await (pool.aclose() if hasattr(pool, "aclose") else pool.close())
            return "arq"
        except Exception as e:  # noqa: BLE001
            if mode == "arq":
                raise
            log.warning("Redis/arq not reachable (%s): running %s in this process", type(e).__name__, arq_function)
    t = asyncio.create_task(run(job_id))
    _tasks.add(t)  # strong reference until done
    t.add_done_callback(_tasks.discard)
    return "inprocess"
