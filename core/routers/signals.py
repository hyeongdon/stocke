import logging
from fastapi import APIRouter, HTTPException
from core.models import (
    PendingBuySignal,
    Position,
    StrategySignal,
    get_auto_trade_settings_row,
    get_db,
)
from sqlalchemy.orm import Session
from core.config import Config
from managers.signal_manager import signal_manager
from utils.datetime_kst import utc_naive_to_api_iso
from core.app_context import kiwoom_api

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("/signals/pending")
async def get_pending_signals(limit: int = 100, status: str = "PENDING", skip_price: bool = False):
    """매수대기(PENDING) 신호 목록 조회. status=ALL|WATCHING|PENDING 등, skip_price=True면 현재가 조회 생략"""
    try:
        logger.info(f"[PENDING_API] request: limit={limit} status={status} skip_price={skip_price}")
        items = []
        for db in get_db():
            session: Session = db
            # 디버그: 전체/페딩 카운트 로깅
            total_all = session.query(PendingBuySignal).count()
            total_pending = session.query(PendingBuySignal).filter(PendingBuySignal.status == "PENDING").count()
            logger.info(f"[PENDING_API] DB URL={Config.DATABASE_URL} total_all={total_all} total_pending={total_pending}")

            q = session.query(PendingBuySignal)
            if status.upper() != "ALL":
                q = q.filter(PendingBuySignal.status == status.upper())
            rows = q.order_by(PendingBuySignal.detected_at.desc()).limit(limit).all()
            logger.info(f"[PENDING_API] rows fetched={len(rows)}")
            
            # 자동매매 설정을 미리 조회 (반복문 밖으로 이동)
            auto_trade_settings = get_auto_trade_settings_row(session)
            max_invest_amount = auto_trade_settings.max_invest_amount if auto_trade_settings else 100000
            
            for i, r in enumerate(rows):
                # Position 조회
                position = session.query(Position).filter(Position.signal_id == r.id).first()
                
                # ⚠️ API 호출 제한으로 인해 현재가 조회 기본값을 skip_price=True로 변경
                # DB에 저장된 target_price를 우선 사용
                current_price = getattr(r, "target_price", 0) or 0
                
                # skip_price=False인 경우에만 API 호출 (수동 요청 시)
                if not skip_price and current_price == 0:
                    try:
                        current_price = await kiwoom_api.get_current_price(r.stock_code)
                        logger.debug(f"[PENDING_API] 현재가 조회 성공: {r.stock_code} = {current_price}")
                    except Exception as e:
                        logger.warning(f"[PENDING_API] 현재가 조회 실패 {r.stock_code}: {e}")
                        current_price = 0
                
                # 매수 수량 계산
                target_quantity = max_invest_amount // current_price if current_price and current_price > 0 else 0
                if target_quantity < 1:
                    target_quantity = 1
                
                # 매수 금액 계산
                target_amount = target_quantity * current_price if current_price and current_price > 0 else 0
                
                # Signal 기본 정보
                signal_data = {
                    "id": r.id,
                    "condition_id": r.condition_id,
                    "stock_code": r.stock_code,
                    "stock_name": r.stock_name,
                    "detected_at": utc_naive_to_api_iso(r.detected_at),
                    "status": r.status,
                    "signal_type": getattr(r, "signal_type", "condition"),
                    "failure_reason": getattr(r, "failure_reason", None),
                    "target_price": getattr(r, "target_price", None),
                    "current_price": current_price,
                    "target_quantity": target_quantity,
                    "target_amount": target_amount,
                    "additional_data": getattr(r, "additional_data", None),
                }
                
                # Position 정보 추가
                if position:
                    signal_data["position"] = {
                        "id": position.id,
                        "buy_price": position.buy_price,
                        "buy_quantity": position.buy_quantity,
                        "buy_amount": position.buy_amount,
                        "current_price": position.current_price or position.buy_price,
                        "stop_loss_price": position.stop_loss_price,
                        "take_profit_price": position.take_profit_price,
                        "status": position.status,
                        "actual_buy_amount": getattr(position, 'actual_buy_amount', None),
                        "current_profit_loss": position.current_profit_loss,
                        "current_profit_loss_rate": position.current_profit_loss_rate,
                        "buy_time": utc_naive_to_api_iso(position.buy_time),
                    }
                
                items.append(signal_data)
        payload = {"items": items, "total": len(items), "_debug": {"db": Config.DATABASE_URL, "limit": limit, "status": status}}
        logger.info(f"[PENDING_API] response total={payload['total']}")
        return payload
    except Exception as e:
        logger.error(f"매수대기 신호 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="매수대기 신호 조회 실패")

@router.get("/signals/statistics")
async def get_signal_statistics():
    """신호 통계 조회"""
    try:
        stats = await signal_manager.get_signal_statistics()
        return stats
    except Exception as e:
        logger.error(f"신호 통계 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="신호 통계 조회 중 오류가 발생했습니다.")

@router.post("/signals/cleanup")
async def cleanup_old_signals(days: int = 7):
    """오래된 신호 정리"""
    try:
        deleted_count = await signal_manager.cleanup_old_signals(days)
        return {
            "message": f"오래된 신호 {deleted_count}개가 정리되었습니다.",
            "deleted_count": deleted_count
        }
    except Exception as e:
        logger.error(f"신호 정리 오류: {e}")
        raise HTTPException(status_code=500, detail="신호 정리 중 오류가 발생했습니다.")

@router.post("/signals/cleanup-failed")
async def cleanup_failed_signals():
    """실패한 신호 일괄 정리"""
    try:
        deleted_count = 0
        for db in get_db():
            session: Session = db
            # FAILED 상태인 Signal 조회
            failed_signals = session.query(PendingBuySignal).filter(
                PendingBuySignal.status == "FAILED"
            ).all()
            
            # 관련 Position이 없는 Signal만 삭제
            for signal in failed_signals:
                position = session.query(Position).filter(Position.signal_id == signal.id).first()
                if not position:  # Position이 없으면 삭제
                    session.delete(signal)
                    deleted_count += 1
            
            session.commit()
            break
        
        logger.info(f"🗑️ [API] 실패한 신호 {deleted_count}개 정리 완료")
        return {
            "message": f"실패한 신호 {deleted_count}개가 정리되었습니다.",
            "deleted_count": deleted_count
        }
    except Exception as e:
        logger.error(f"실패 신호 정리 오류: {e}")
        raise HTTPException(status_code=500, detail="실패 신호 정리 중 오류가 발생했습니다.")

@router.get("/signals/by-strategy/{strategy_id}")
async def get_strategy_signals(strategy_id: int, limit: int = 50):
    """특정 전략의 신호 조회"""
    try:
        for db in get_db():
            session: Session = db
            
            signals = session.query(StrategySignal).filter(
                StrategySignal.strategy_id == strategy_id
            ).order_by(StrategySignal.detected_at.desc()).limit(limit).all()
            
            result = []
            for signal in signals:
                result.append({
                    "id": signal.id,
                    "stock_code": signal.stock_code,
                    "stock_name": signal.stock_name,
                    "signal_type": signal.signal_type,
                    "signal_value": signal.signal_value,
                    "detected_at": utc_naive_to_api_iso(signal.detected_at),
                    "status": signal.status,
                    "additional_data": signal.additional_data
                })
            
            return {"signals": result}
    except Exception as e:
        logger.error(f"전략 신호 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="전략 신호 조회 중 오류가 발생했습니다.")

# ===== 관심종목 동기화 관리 API =====

@router.delete("/signals/pending")
async def clear_pending_signals():
    """매수대기 신호 목록 전체 삭제"""
    try:
        deleted_count = 0
        for db in get_db():
            session: Session = db
            try:
                # PENDING 상태인 모든 신호 삭제
                pending_signals = session.query(PendingBuySignal).filter(
                    PendingBuySignal.status == "PENDING"
                ).all()
                
                for signal in pending_signals:
                    session.delete(signal)
                    deleted_count += 1
                
                session.commit()
                logger.info(f"매수대기 신호 {deleted_count}개 삭제 완료")
                break
            except Exception as e:
                logger.error(f"매수대기 신호 삭제 오류: {e}")
                session.rollback()
                continue
        
        return {"message": f"매수대기 신호 {deleted_count}개가 삭제되었습니다."}
    except Exception as e:
        logger.error(f"매수대기 신호 삭제 중 오류: {e}")
        raise HTTPException(status_code=500, detail="매수대기 신호 삭제 중 오류가 발생했습니다.")

@router.delete("/signals/all")
async def clear_all_signals():
    """모든 신호 목록 삭제 (PENDING, ORDERED, FAILED 등)"""
    try:
        deleted_count = 0
        for db in get_db():
            session: Session = db
            try:
                # 모든 신호 삭제
                all_signals = session.query(PendingBuySignal).all()
                
                for signal in all_signals:
                    session.delete(signal)
                    deleted_count += 1
                
                session.commit()
                logger.info(f"모든 신호 {deleted_count}개 삭제 완료")
                break
            except Exception as e:
                logger.error(f"모든 신호 삭제 오류: {e}")
                session.rollback()
                continue
        
        return {"message": f"모든 신호 {deleted_count}개가 삭제되었습니다."}
    except Exception as e:
        logger.error(f"모든 신호 삭제 중 오류: {e}")
        raise HTTPException(status_code=500, detail="모든 신호 삭제 중 오류가 발생했습니다.")

# ===== 전략별 차트 시각화 API =====
