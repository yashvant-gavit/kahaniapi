import os

os.environ["ENV"] = "test"
os.environ["ANTHROPIC_API_KEY"] = ""
os.environ["ADMIN_API_KEY"] = "adm"
os.environ["JWT_SECRET"] = "test-secret"
os.environ["MEDIA_DIR"] = "/tmp/kahani_test_media"  # StaticFiles mount is created at import time

import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from app.core import db
from app.core.db import Base
from app.main import app
from app.services import llm as llm_mod
from app.services import premium as premium_mod


@pytest_asyncio.fixture
async def client(tmp_path):
    # Set TEST_DATABASE_URL (postgresql+asyncpg://...) to run the suite on real Postgres.
    engine = db.init_engine(os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/t.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    llm_mod.set_llm(llm_mod.FakeLLM())
    premium_mod.set_verifier(None)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        yield c
    await engine.dispose()


async def register(client, device_id="device-0001-abcdef") -> dict:
    r = await client.post("/v1/devices/register", json={"device_id": device_id, "fcm_token": "tok-" + device_id})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}
