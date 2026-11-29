from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_session
from app.core.security import current_device
from app.models import Device, Entitlement
from app.services import premium as svc
from app.services.premium import is_premium

router = APIRouter(prefix="/v1/premium", tags=["premium"])


class VerifyIn(BaseModel):
    product_id: str = Field(min_length=1, max_length=128)
    purchase_token: str = Field(min_length=10, max_length=512)


class PremiumOut(BaseModel):
    premium: bool
    product_id: str | None = None
    kind: str | None = None  # subscription | lifetime
    access_until: datetime | None = None  # None + premium=true => lifetime
    auto_renewing: bool = False
    state: str | None = None


async def _out(session: AsyncSession, device: Device) -> PremiumOut:
    prem = await is_premium(session, device)
    ent = (
        await session.execute(
            select(Entitlement).where(Entitlement.device_id == device.id).order_by(Entitlement.active.desc(), Entitlement.id.desc()).limit(1)
        )
    ).scalar_one_or_none()
    if ent is None:
        return PremiumOut(premium=False)
    return PremiumOut(
        premium=prem, product_id=ent.product_id, kind=ent.kind, access_until=ent.access_until,
        auto_renewing=ent.auto_renewing, state=ent.state,
    )


@router.get("/status", response_model=PremiumOut)
async def status(device: Device = Depends(current_device), session: AsyncSession = Depends(get_session)):
    return await _out(session, device)


@router.post("/verify", response_model=PremiumOut)
async def verify(body: VerifyIn, device: Device = Depends(current_device), session: AsyncSession = Depends(get_session)):
    """After a Play purchase (or on app start for 'restore purchases'): send the purchase token here.

    `premium` in the response tells whether ads are now off. The same token always moves to the device that sends it,
    so a reinstall/new phone can restore by calling this again with the token from BillingClient.queryPurchasesAsync.
    """
    try:
        await svc.verify_and_grant(session, device, body.product_id, body.purchase_token)
    except svc.UnknownProduct:
        raise HTTPException(422, {"code": "unknown_product", "message": "यह प्रोडक्ट पहचाना नहीं गया।"})
    except svc.InvalidPurchase:
        raise HTTPException(422, {"code": "invalid_purchase", "message": "खरीदारी की पुष्टि नहीं हो पाई।"})
    except svc.PlayError:
        raise HTTPException(503, {"code": "billing_unavailable", "message": "अभी पुष्टि नहीं हो पाई, थोड़ी देर बाद कोशिश करें।"})
    return await _out(session, device)
