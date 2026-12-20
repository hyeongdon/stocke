import logging
import asyncio
from fastapi import APIRouter, HTTPException
from core.models import get_auto_trade_settings_row, get_db
from managers.condition_monitor import condition_monitor
from managers.signal_manager import signal_manager
from api.api_rate_limiter import api_rate_limiter
from managers.buy_order_executor import buy_order_executor
from managers.strategy_manager import strategy_manager
from managers.stop_loss_manager import stop_loss_manager
from managers.auto_trade_scanner import auto_trade_scanner
from managers.scalping_strategy import scalping_manager
from managers.cleanup_scheduler import cleanup_scheduler
from utils.market_hours import (
    in_linked_trading_session,
    is_stop_loss_monitoring_session,
    linked_trading_session_window_str,
    stop_loss_monitoring_window_str,
)
from utils.datetime_kst import kst_now_iso
from core.app_context import _schedule_stop_loss_monitoring

logger = logging.getLogger(__name__)
router = APIRouter()


# 모니터링 제어 API
@router.post("/monitoring/start")
async def start_monitoring():
    """(비활성) 예전 조건식 주기 검색 — 대시보드 자동매매 ON을 사용하세요."""
    logger.info("🌐 [API] /monitoring/start 호출 — 거부 (대시보드 자동매매 사용)")
    await condition_monitor.stop_all_monitoring()
    raise HTTPException(
        status_code=400,
        detail="조건식 주기 검색은 중단되었습니다. 대시보드(/dashboard)에서 '자동매매 시작'을 사용하세요.",
    )

@router.post("/monitoring/stop")
async def stop_monitoring():
    """모든 조건식 모니터링 중지"""
    logger.info("🌐 [API] /monitoring/stop 엔드포인트 호출됨")
    try:
        await condition_monitor.stop_all_monitoring()
        logger.info("🌐 [API] 모니터링 중지 성공")
        return {
            "message": "모니터링이 중지되었습니다.",
            "is_running": False,
            "is_monitoring": False
        }
    except Exception as e:
        logger.error(f"🌐 [API] 모니터링 중지 오류: {e}")
        raise HTTPException(status_code=500, detail="모니터링 중지 중 오류가 발생했습니다.")


# ===== 실시간 3분봉 API (WebSocket 체결 집계, API 제한 없음) =====
# ※ 고정 경로(stats, market-close-cleanup)를 {stock_code} 앞에 선언해야
#   FastAPI가 파라미터 라우트보다 먼저 매칭한다.

@router.get("/monitoring/status")
async def get_monitoring_status():
    """모니터링 상태 조회 (개선된 상태 정보 포함)"""
    logger.info("🌐 [API] /monitoring/status 엔드포인트 호출됨")
    try:
        # 기본 모니터링 상태
        monitoring_status = await condition_monitor.get_monitoring_status()
        
        # 신호 통계
        signal_stats = await signal_manager.get_signal_statistics()
        
        # API 제한 상태
        api_status = api_rate_limiter.get_status_info()
        
        # 매수 주문 실행기 상태
        buy_executor_status = buy_order_executor.get_status()

        # 자동매매 스캐너 상태
        scanner_status = auto_trade_scanner.get_status()

        settings_row = None
        for db in get_db():
            settings_row = get_auto_trade_settings_row(db)
            break
        session_window = (
            linked_trading_session_window_str(settings_row) if settings_row else None
        )
        
        # 통합 상태 정보
        status = {
            "monitoring": monitoring_status,
            "auto_trade_scanner": scanner_status,
            "signals": signal_stats,
            "api_limiter": api_status,
            "buy_executor": buy_executor_status,
            "linked_session_window": session_window,
            "stop_loss_session_window": stop_loss_monitoring_window_str(),
            "trade_start_time": settings_row.trade_start_time if settings_row else None,
            "trade_end_time": settings_row.trade_end_time if settings_row else None,
            "in_linked_session": in_linked_trading_session(settings_row) if settings_row else False,
            "in_stop_loss_session": is_stop_loss_monitoring_session(settings_row),
            "timestamp": kst_now_iso()
        }
        
        logger.info(f"🌐 [API] 모니터링 상태 조회 성공")
        return status
    except Exception as e:
        logger.error(f"🌐 [API] 모니터링 상태 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="모니터링 상태 조회 중 오류가 발생했습니다.")

@router.get("/buy-executor/status")
async def get_buy_executor_status():
    """매수 주문 실행기 상태 조회"""
    try:
        status = {
            "is_running": buy_order_executor.is_running,
            "auto_trade_settings_loaded": buy_order_executor.auto_trade_settings is not None,
            "auto_trade_enabled": buy_order_executor.auto_trade_settings.is_enabled if buy_order_executor.auto_trade_settings else False,
            "max_invest_amount": buy_order_executor.auto_trade_settings.max_invest_amount if buy_order_executor.auto_trade_settings else 0,
            "max_retry_attempts": buy_order_executor.max_retry_attempts,
            "retry_delay_seconds": buy_order_executor.retry_delay_seconds
        }
        return status
    except Exception as e:
        logger.error(f"매수 주문 실행기 상태 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="매수 주문 실행기 상태 조회 중 오류가 발생했습니다.")

@router.post("/buy-executor/start")
async def start_buy_executor():
    """매수 주문 실행기 시작"""
    try:
        if not buy_order_executor.is_running:
            asyncio.create_task(buy_order_executor.start_processing())
            return {"message": "매수 주문 실행기가 시작되었습니다."}
        else:
            return {"message": "매수 주문 실행기가 이미 실행 중입니다."}
    except Exception as e:
        logger.error(f"매수 주문 실행기 시작 오류: {e}")
        raise HTTPException(status_code=500, detail="매수 주문 실행기 시작 중 오류가 발생했습니다.")

@router.post("/buy-executor/stop")
async def stop_buy_executor():
    """매수 주문 실행기 중지"""
    try:
        await buy_order_executor.stop_processing()
        return {"message": "매수 주문 실행기가 중지되었습니다."}
    except Exception as e:
        logger.error(f"매수 주문 실행기 중지 오류: {e}")
        raise HTTPException(status_code=500, detail="매수 주문 실행기 중지 중 오류가 발생했습니다.")

# ===== 관심종목 관리 API =====

@router.post("/strategy/start")
async def start_strategy_monitoring():
    """전략 모니터링 시작"""
    try:
        await strategy_manager.start_strategy_monitoring()
        return {"message": "전략 모니터링이 시작되었습니다."}
    except Exception as e:
        logger.error(f"전략 모니터링 시작 오류: {e}")
        raise HTTPException(status_code=500, detail="전략 모니터링 시작 중 오류가 발생했습니다.")

@router.post("/strategy/stop")
async def stop_strategy_monitoring():
    """전략 모니터링 중지"""
    try:
        await strategy_manager.stop_strategy_monitoring()
        return {"message": "전략 모니터링이 중지되었습니다."}
    except Exception as e:
        logger.error(f"전략 모니터링 중지 오류: {e}")
        raise HTTPException(status_code=500, detail="전략 모니터링 중지 중 오류가 발생했습니다.")

@router.get("/strategy/status")
async def get_strategy_status():
    """전략 모니터링 상태 조회"""
    try:
        # strategy_manager에서 상태 조회
        status = await strategy_manager.get_monitoring_status()
        return status
    except Exception as e:
        logger.error(f"전략 모니터링 상태 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="전략 모니터링 상태 조회 중 오류가 발생했습니다.")

# ===== 전략 신호 조회 API =====

@router.post("/scalping/start")
async def start_scalping():
    """스캘핑 전략 시작"""
    try:
        await scalping_manager.start_scalping_monitoring()
        return {"message": "스캘핑 전략이 시작되었습니다."}
    except Exception as e:
        logger.error(f"스캘핑 전략 시작 오류: {e}")
        raise HTTPException(status_code=500, detail="스캘핑 전략 시작 중 오류가 발생했습니다.")

@router.post("/scalping/stop")
async def stop_scalping():
    """스캘핑 전략 중지"""
    try:
        await scalping_manager.stop_scalping_monitoring()
        return {"message": "스캘핑 전략이 중지되었습니다."}
    except Exception as e:
        logger.error(f"스캘핑 전략 중지 오류: {e}")
        raise HTTPException(status_code=500, detail="스캘핑 전략 중지 중 오류가 발생했습니다.")

@router.get("/scalping/status")
async def get_scalping_status():
    """스캘핑 전략 상태 조회"""
    try:
        status = await scalping_manager.get_scalping_status()
        return status
    except Exception as e:
        logger.error(f"스캘핑 전략 상태 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="스캘핑 전략 상태 조회 중 오류가 발생했습니다.")

# ===== 매수대기 목록 정리 API =====

@router.post("/cleanup/manual")
async def manual_cleanup():
    """매수대기 목록 수동 정리"""
    try:
        result = await cleanup_scheduler.manual_cleanup()
        return result
    except Exception as e:
        logger.error(f"수동 정리 오류: {e}")
        raise HTTPException(status_code=500, detail="수동 정리 중 오류가 발생했습니다.")

@router.get("/cleanup/status")
async def get_cleanup_status():
    """정리 스케줄러 상태 조회"""
    try:
        status = await cleanup_scheduler.get_cleanup_status()
        return status
    except Exception as e:
        logger.error(f"정리 상태 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="정리 상태 조회 중 오류가 발생했습니다.")

@router.get("/stop-loss/status")
async def get_stop_loss_status():
    """손절/익절 모니터링 상태 조회"""
    try:
        status = await stop_loss_manager.get_monitoring_status()
        return status
    except Exception as e:
        logger.error(f"손절/익절 모니터링 상태 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="손절/익절 모니터링 상태 조회 중 오류가 발생했습니다.")

@router.post("/stop-loss/reconcile")
async def reconcile_stop_loss():
    """키움 계좌 잔고 기준 매도 체결 확정 및 포지션 DB 동기화."""
    try:
        await stop_loss_manager._reconcile_sell_orders_and_holdings()
        return {"success": True, "message": "계좌 잔고와 포지션 동기화 완료"}
    except Exception as e:
        logger.error(f"손절/익절 동기화 오류: {e}")
        raise HTTPException(status_code=500, detail="포지션 동기화 중 오류가 발생했습니다.")

@router.post("/stop-loss/start")
async def start_stop_loss_monitoring():
    """손절/익절 모니터링 시작"""
    try:
        _schedule_stop_loss_monitoring()
        if stop_loss_manager.monitoring_task_running():
            logger.info("🛡️ [API] 손절/익절 모니터링 시작 요청")
            return {"message": "손절/익절 모니터링이 시작되었습니다.", "is_running": True}
        else:
            return {"message": "손절/익절 모니터링이 이미 실행 중입니다.", "is_running": True}
    except Exception as e:
        logger.error(f"손절/익절 모니터링 시작 오류: {e}")
        raise HTTPException(status_code=500, detail="손절/익절 모니터링 시작 중 오류가 발생했습니다.")

@router.post("/stop-loss/stop")
async def stop_stop_loss_monitoring():
    """손절/익절 모니터링 중지"""
    try:
        await stop_loss_manager.stop_monitoring()
        logger.info("🛡️ [API] 손절/익절 모니터링 중지 요청")
        return {"message": "손절/익절 모니터링이 중지되었습니다.", "is_running": False}
    except Exception as e:
        logger.error(f"손절/익절 모니터링 중지 오류: {e}")
        raise HTTPException(status_code=500, detail="손절/익절 모니터링 중지 중 오류가 발생했습니다.")
