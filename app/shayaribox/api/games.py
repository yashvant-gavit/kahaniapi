from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_session
from app.core.security import current_device
from app.shayaribox.schemas import TruthDareOut
from app.shayaribox.services import games as svc

router = APIRouter(prefix="/v1/shayaribox/games", tags=["shayaribox"], dependencies=[Depends(current_device)])


@router.get("/truth-dare", response_model=TruthDareOut)
async def truth_dare(session: AsyncSession = Depends(get_session)):
    """Prompts for Spin the Bottle. The app merges them with its built-in ones."""
    return TruthDareOut(**await svc.truth_dare(session))
