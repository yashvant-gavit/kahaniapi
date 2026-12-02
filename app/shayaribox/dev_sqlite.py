"""Local SQLite database for running the API without Docker/Postgres (dev only).

    python -m app.shayaribox.dev_sqlite      # needs DATABASE_URL=sqlite+aiosqlite:///./local_dev.db in .env

The old Kahani migrations use ALTER constraint, which SQLite cannot do, so the Kahani tables are created from the
models and stamped at 0008; then the real ShayariBox migrations (0009+) run through Alembic. Run it again after
pulling new migrations: an existing database is only upgraded. With Postgres just run `alembic upgrade head` instead.
"""
import asyncio
import subprocess
import sys

from app.core import db
from app.core.config import get_settings
from app.core.db import Base


async def _create_kahani_tables() -> bool:
    """Returns False when the database is already set up (ShayariBox tables exist)."""
    import app.models  # noqa: F401
    from sqlalchemy import inspect

    engine = db.init_engine()
    async with engine.begin() as conn:
        if await conn.run_sync(lambda c: inspect(c).has_table("sb_categories")):
            await engine.dispose()
            return False
        await conn.run_sync(lambda c: Base.metadata.create_all(
            c, tables=[t for name, t in Base.metadata.tables.items() if not name.startswith("sb_")]))
    await engine.dispose()
    return True


def main() -> int:
    if not get_settings().database_url.startswith("sqlite"):
        print("DATABASE_URL is not SQLite: use `alembic upgrade head`.")
        return 2
    alembic = [sys.executable, "-m", "alembic"]
    if asyncio.run(_create_kahani_tables()):
        subprocess.run([*alembic, "stamp", "0008"], check=True)
    subprocess.run([*alembic, "upgrade", "head"], check=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
