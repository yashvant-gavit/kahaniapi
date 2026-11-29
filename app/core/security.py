import uuid
from datetime import datetime, timedelta, timezone

import jwt
from fastapi import Depends, Header, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.db import get_session
from app.models import Device


def create_device_token(device_pk: uuid.UUID) -> str:
    s = get_settings()
    payload = {
        "sub": str(device_pk),
        "exp": datetime.now(timezone.utc) + timedelta(days=s.jwt_expire_days),
    }
    return jwt.encode(payload, s.jwt_secret, algorithm="HS256")


async def current_device(
    authorization: str | None = Header(default=None),
    session: AsyncSession = Depends(get_session),
) -> Device:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Token missing")
    token = authorization.split(" ", 1)[1]
    try:
        data = jwt.decode(token, get_settings().jwt_secret, algorithms=["HS256"])
        pk = uuid.UUID(data["sub"])
    except (jwt.PyJWTError, ValueError, KeyError):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Token invalid")
    device = (await session.execute(select(Device).where(Device.id == pk))).scalar_one_or_none()
    if device is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Device not found")
    return device


async def require_admin(x_admin_key: str | None = Header(default=None)) -> None:
    if not x_admin_key or x_admin_key != get_settings().admin_api_key:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Admin key required")
