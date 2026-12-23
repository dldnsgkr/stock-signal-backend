import logging
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.engine import checkup_store

router = APIRouter(prefix="/checkup", tags=["checkup"])
logger = logging.getLogger(__name__)


class CheckupRequest(BaseModel):
    market: Literal["KR", "US"]


@router.post("/run")
async def run_checkup(req: CheckupRequest, db: AsyncSession = Depends(get_db)):
    """이번 실행에서 받은 시세로 종목 점검을 계산해 저장한다. 가격 수집이 끝난 뒤 같은 컴퓨터에서 부른다"""
    try:
        return await checkup_store.run(db, req.market)
    except Exception as e:
        logger.exception(f"종목 점검 실패 ({req.market})")
        await db.rollback()
        streak = await checkup_store.record_failure(db, req.market, e)
        raise HTTPException(status_code=500, detail={"error": str(e)[:500], "not_ok_streak": streak})
