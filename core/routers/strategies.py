import logging
from fastapi import APIRouter, HTTPException
from datetime import datetime
from core.models import TradingStrategy, get_db
from sqlalchemy.orm import Session
from pydantic import BaseModel

logger = logging.getLogger(__name__)
router = APIRouter()


class StrategyConfigureRequest(BaseModel):
    strategy_type: str  # MOMENTUM, DISPARITY, BOLLINGER, RSI
    parameters: dict

class StrategyToggleRequest(BaseModel):
    strategy_id: int
    is_enabled: bool

@router.get("/strategies/")
async def get_strategies():
    """전략 목록 조회"""
    try:
        for db in get_db():
            session: Session = db
            strategies = session.query(TradingStrategy).order_by(TradingStrategy.strategy_type).all()
            
            result = []
            for strategy in strategies:
                result.append({
                    "id": strategy.id,
                    "strategy_name": strategy.strategy_name,
                    "strategy_type": strategy.strategy_type,
                    "is_enabled": strategy.is_enabled,
                    "parameters": strategy.parameters,
                    "updated_at": strategy.updated_at.isoformat()
                })
            
            return {"strategies": result}
    except Exception as e:
        logger.error(f"전략 목록 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="전략 목록 조회 중 오류가 발생했습니다.")

@router.post("/strategies/{strategy_type}/configure")
async def configure_strategy(strategy_type: str, req: StrategyConfigureRequest):
    """전략 파라미터 설정"""
    try:
        valid_types = ["MOMENTUM", "DISPARITY", "BOLLINGER", "RSI", "ICHIMOKU", "CHAIKIN", "MA1592"]
        if strategy_type not in valid_types:
            raise HTTPException(status_code=400, detail=f"유효하지 않은 전략 타입입니다: {strategy_type}")
        
        for db in get_db():
            session: Session = db
            
            strategy = session.query(TradingStrategy).filter(
                TradingStrategy.strategy_type == strategy_type
            ).first()
            
            if not strategy:
                raise HTTPException(status_code=404, detail=f"전략을 찾을 수 없습니다: {strategy_type}")
            
            strategy.parameters = req.parameters
            strategy.updated_at = datetime.utcnow()
            session.commit()
            
            logger.info(f"전략 파라미터 설정 완료: {strategy.strategy_name}")
            return {"message": f"전략 파라미터가 설정되었습니다: {strategy.strategy_name}"}
            
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"전략 파라미터 설정 오류: {e}")
        raise HTTPException(status_code=500, detail="전략 파라미터 설정 중 오류가 발생했습니다.")

@router.put("/strategies/{strategy_id}/toggle")
async def toggle_strategy(strategy_id: int, req: StrategyToggleRequest):
    """전략 활성화/비활성화"""
    try:
        for db in get_db():
            session: Session = db
            
            strategy = session.query(TradingStrategy).filter(
                TradingStrategy.id == strategy_id
            ).first()
            
            if not strategy:
                raise HTTPException(status_code=404, detail=f"전략을 찾을 수 없습니다: {strategy_id}")
            
            strategy.is_enabled = req.is_enabled
            strategy.updated_at = datetime.utcnow()
            session.commit()
            
            status = "활성화" if req.is_enabled else "비활성화"
            logger.info(f"전략 {status} 완료: {strategy.strategy_name}")
            return {"message": f"전략이 {status}되었습니다: {strategy.strategy_name}"}
            
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"전략 토글 오류: {e}")
        raise HTTPException(status_code=500, detail="전략 토글 중 오류가 발생했습니다.")

# ===== 전략 모니터링 관리 API =====
