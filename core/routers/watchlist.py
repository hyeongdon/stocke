import logging
from fastapi import APIRouter, HTTPException
from typing import Optional
from core.models import WatchlistStock, get_db
from sqlalchemy.orm import Session
from pydantic import BaseModel
from managers.watchlist_sync_manager import watchlist_sync_manager
logger = logging.getLogger(__name__)
router = APIRouter()


# 관심종목 관리용 Pydantic 모델들
class WatchlistAddRequest(BaseModel):
    stock_code: str
    stock_name: str
    notes: Optional[str] = None

class WatchlistToggleRequest(BaseModel):
    stock_code: str
    is_active: bool


@router.get("/watchlist/")
async def get_watchlist():
    """관심종목 목록 조회 (수기등록과 조건식 종목 구분)"""
    try:
        for db in get_db():
            session: Session = db
            watchlist = session.query(WatchlistStock).order_by(WatchlistStock.added_at.desc()).all()
            
            result = []
            for stock in watchlist:
                result.append({
                    "id": stock.id,
                    "stock_code": stock.stock_code,
                    "stock_name": stock.stock_name,
                    "added_at": stock.added_at.isoformat(),
                    "is_active": stock.is_active,
                    "notes": stock.notes,
                    "source_type": stock.source_type,
                    "condition_id": stock.condition_id,
                    "condition_name": stock.condition_name,
                    "last_condition_check": stock.last_condition_check.isoformat() if stock.last_condition_check else None,
                    "condition_status": stock.condition_status
                })
            
            return {"watchlist": result}
    except Exception as e:
        logger.error(f"관심종목 목록 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="관심종목 목록 조회 중 오류가 발생했습니다.")

@router.post("/watchlist/add")
async def add_watchlist_stock(req: WatchlistAddRequest):
    """관심종목 추가"""
    try:
        for db in get_db():
            session: Session = db
            
            # 중복 확인
            existing = session.query(WatchlistStock).filter(
                WatchlistStock.stock_code == req.stock_code
            ).first()
            
            if existing:
                raise HTTPException(status_code=400, detail=f"이미 관심종목에 등록된 종목입니다: {req.stock_code}")
            
            # 새 관심종목 추가 (수기등록으로 표시)
            new_stock = WatchlistStock(
                stock_code=req.stock_code,
                stock_name=req.stock_name,
                notes=req.notes,
                is_active=True,
                source_type="MANUAL"
            )
            
            session.add(new_stock)
            session.commit()
            
            logger.info(f"관심종목 추가 완료: {req.stock_name}({req.stock_code})")
            return {"message": f"관심종목이 추가되었습니다: {req.stock_name}({req.stock_code})"}
            
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"관심종목 추가 오류: {e}")
        raise HTTPException(status_code=500, detail="관심종목 추가 중 오류가 발생했습니다.")

@router.delete("/watchlist/{stock_code}")
async def remove_watchlist_stock(stock_code: str):
    """관심종목 제거"""
    try:
        for db in get_db():
            session: Session = db
            
            stock = session.query(WatchlistStock).filter(
                WatchlistStock.stock_code == stock_code
            ).first()
            
            if not stock:
                raise HTTPException(status_code=404, detail=f"관심종목을 찾을 수 없습니다: {stock_code}")
            
            session.delete(stock)
            session.commit()
            
            logger.info(f"관심종목 제거 완료: {stock.stock_name}({stock_code})")
            return {"message": f"관심종목이 제거되었습니다: {stock.stock_name}({stock_code})"}
            
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"관심종목 제거 오류: {e}")
        raise HTTPException(status_code=500, detail="관심종목 제거 중 오류가 발생했습니다.")

@router.put("/watchlist/{stock_code}/toggle")
async def toggle_watchlist_stock(stock_code: str, req: WatchlistToggleRequest):
    """관심종목 활성화/비활성화"""
    try:
        for db in get_db():
            session: Session = db
            
            stock = session.query(WatchlistStock).filter(
                WatchlistStock.stock_code == stock_code
            ).first()
            
            if not stock:
                raise HTTPException(status_code=404, detail=f"관심종목을 찾을 수 없습니다: {stock_code}")
            
            stock.is_active = req.is_active
            session.commit()
            
            status = "활성화" if req.is_active else "비활성화"
            logger.info(f"관심종목 {status} 완료: {stock.stock_name}({stock_code})")
            return {"message": f"관심종목이 {status}되었습니다: {stock.stock_name}({stock_code})"}
            
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"관심종목 토글 오류: {e}")
        raise HTTPException(status_code=500, detail="관심종목 토글 중 오류가 발생했습니다.")

# ===== 전략 설정 관리 API =====

@router.post("/watchlist/sync/start")
async def start_watchlist_sync():
    """관심종목 동기화 시작"""
    try:
        await watchlist_sync_manager.start_auto_sync()
        return {"message": "관심종목 동기화가 시작되었습니다."}
    except Exception as e:
        logger.error(f"관심종목 동기화 시작 오류: {e}")
        raise HTTPException(status_code=500, detail="관심종목 동기화 시작 중 오류가 발생했습니다.")

@router.post("/watchlist/sync/stop")
async def stop_watchlist_sync():
    """관심종목 동기화 중지"""
    try:
        await watchlist_sync_manager.stop_auto_sync()
        return {"message": "관심종목 동기화가 중지되었습니다."}
    except Exception as e:
        logger.error(f"관심종목 동기화 중지 오류: {e}")
        raise HTTPException(status_code=500, detail="관심종목 동기화 중지 중 오류가 발생했습니다.")

@router.get("/watchlist/sync/status")
async def get_watchlist_sync_status():
    """관심종목 동기화 상태 조회"""
    try:
        status = await watchlist_sync_manager.get_sync_status()
        return status
    except Exception as e:
        logger.error(f"관심종목 동기화 상태 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="관심종목 동기화 상태 조회 중 오류가 발생했습니다.")

@router.post("/watchlist/sync/manual")
async def manual_watchlist_sync():
    """관심종목 수동 동기화"""
    try:
        await watchlist_sync_manager.sync_all_conditions()
        return {"message": "관심종목 수동 동기화가 완료되었습니다."}
    except Exception as e:
        logger.error(f"관심종목 수동 동기화 오류: {e}")
        raise HTTPException(status_code=500, detail="관심종목 수동 동기화 중 오류가 발생했습니다.")

@router.get("/watchlist/sync/config")
async def get_watchlist_sync_config():
    """관심종목 동기화 설정 조회"""
    return {
        "target_condition_names": watchlist_sync_manager.target_condition_names,
        "sync_only_target_conditions": watchlist_sync_manager.sync_only_target_conditions,
        "auto_sync_enabled": watchlist_sync_manager.auto_sync_enabled,
        "remove_expired_stocks": watchlist_sync_manager.remove_expired_stocks,
        "expired_threshold_hours": watchlist_sync_manager.expired_threshold_hours
    }

@router.post("/watchlist/sync/config")
async def update_watchlist_sync_config(config: dict):
    """관심종목 동기화 설정 업데이트"""
    try:
        if "target_condition_names" in config:
            watchlist_sync_manager.target_condition_names = config["target_condition_names"]
        if "sync_only_target_conditions" in config:
            watchlist_sync_manager.sync_only_target_conditions = config["sync_only_target_conditions"]
        if "auto_sync_enabled" in config:
            watchlist_sync_manager.auto_sync_enabled = config["auto_sync_enabled"]
        if "remove_expired_stocks" in config:
            watchlist_sync_manager.remove_expired_stocks = config["remove_expired_stocks"]
        if "expired_threshold_hours" in config:
            watchlist_sync_manager.expired_threshold_hours = config["expired_threshold_hours"]
        
        return {"message": "관심종목 동기화 설정이 업데이트되었습니다."}
    except Exception as e:
        logger.error(f"관심종목 동기화 설정 업데이트 오류: {e}")
        raise HTTPException(status_code=500, detail="설정 업데이트 실패")

@router.post("/watchlist/sync/cleanup")
async def cleanup_expired_watchlist_stocks():
    """만료된 관심종목 수동 정리"""
    try:
        await watchlist_sync_manager._cleanup_expired_stocks()
        return {"message": "만료된 관심종목 정리가 완료되었습니다."}
    except Exception as e:
        logger.error(f"만료된 관심종목 정리 오류: {e}")
        raise HTTPException(status_code=500, detail="만료된 관심종목 정리 중 오류가 발생했습니다.")

# ===== 스캘핑 전략 API =====
