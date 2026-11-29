from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_session
from app.core.security import create_device_token, current_device
from app.models import Device
from app.schemas import CheckinOut, DeviceOut, DevicePatch, RegisterIn
from app.services import streak

router = APIRouter(prefix="/v1/devices", tags=["devices"])


def _out(d: Device, token: str | None = None) -> DeviceOut:
    return DeviceOut(
        token=token, streak_count=d.streak_count, longest_streak=d.longest_streak,
        notifications_enabled=d.notifications_enabled, timezone=d.timezone,
    )


@router.post("/register", response_model=DeviceOut)
async def register(body: RegisterIn, session: AsyncSession = Depends(get_session)):
    """Idempotent: same device_id returns the same device with a fresh token."""
    d = (await session.execute(select(Device).where(Device.device_id == body.device_id))).scalar_one_or_none()
    if d is None:
        d = Device(device_id=body.device_id, timezone=body.timezone)
        session.add(d)
    if body.fcm_token:
        d.fcm_token = body.fcm_token
    await session.commit()
    return _out(d, create_device_token(d.id))


@router.get("/me", response_model=DeviceOut)
async def me(device: Device = Depends(current_device)):
    return _out(device)


@router.patch("/me", response_model=DeviceOut)
async def patch_me(
    body: DevicePatch,
    device: Device = Depends(current_device),
    session: AsyncSession = Depends(get_session),
):
    if body.fcm_token is not None:
        device.fcm_token = body.fcm_token or None
    if body.notifications_enabled is not None:
        device.notifications_enabled = body.notifications_enabled
    if body.timezone:
        device.timezone = body.timezone
    session.add(device)
    await session.commit()
    return _out(device)


@router.post("/checkin", response_model=CheckinOut)
async def checkin(device: Device = Depends(current_device), session: AsyncSession = Depends(get_session)):
    """Call once when the app opens. Updates the daily streak."""
    first = streak.checkin(device)
    session.add(device)
    await session.commit()
    return CheckinOut(streak_count=device.streak_count, longest_streak=device.longest_streak, first_today=first)
