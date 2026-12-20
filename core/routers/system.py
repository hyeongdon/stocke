import logging
from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from core.models import get_db
from sqlalchemy.orm import Session
from core.config import Config
from api.api_rate_limiter import api_rate_limiter
from utils.debug_tracer import (
    debug_tracer,
    disable_debug_mode,
    enable_debug_mode,
    is_debug_enabled,
)
from utils.stock_news_progress import get_stock_news_progress
from core.app_context import kiwoom_api
from core.routers.theme_map import theme_map_batch_status

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("/api")
async def api_info():
    """API 정보 엔드포인트"""
    return {
        "message": "키움증권 조건식 모니터링 시스템 API",
        "version": "1.0.0",
        "docs": "/docs",
        "explorer": "/api-explorer",
        "openapi": "/openapi.json",
    }


@router.get("/batch-status/stock-news-progress")
async def stock_news_progress_api():
    """전체 종목 뉴스/키워드 배치 진행률 (경량 폴링용)."""
    try:
        for db in get_db():
            session: Session = db
            return get_stock_news_progress(session)
        raise HTTPException(status_code=500, detail="DB 연결 실패")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"stock-news-progress 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="stock-news-progress 조회 실패")


@router.get("/batch-status")
async def batch_status_api():
    """Phase 1.6: 테마/뉴스 배치 현황 API."""
    return await theme_map_batch_status()


@router.post("/debug/enable")
async def enable_debugging():
    """디버그 모드 활성화 - 함수 호출 추적 시작"""
    try:
        enable_debug_mode()
        debug_tracer.reset_statistics()
        return {
            "message": "디버그 모드가 활성화되었습니다",
            "debug_enabled": True,
            "description": "이제 모든 함수 호출이 상세하게 로깅됩니다"
        }
    except Exception as e:
        logger.error(f"디버그 모드 활성화 오류: {e}")
        raise HTTPException(status_code=500, detail=f"디버그 모드 활성화 실패: {str(e)}")

@router.post("/debug/disable")
async def disable_debugging():
    """디버그 모드 비활성화 - 함수 호출 추적 중지"""
    try:
        # 통계 출력
        debug_tracer.print_statistics()
        
        disable_debug_mode()
        return {
            "message": "디버그 모드가 비활성화되었습니다",
            "debug_enabled": False,
            "description": "로그 레벨이 INFO로 변경되었습니다"
        }
    except Exception as e:
        logger.error(f"디버그 모드 비활성화 오류: {e}")
        raise HTTPException(status_code=500, detail=f"디버그 모드 비활성화 실패: {str(e)}")

@router.get("/debug/status")
async def get_debug_status():
    """디버그 모드 상태 확인"""
    return {
        "debug_enabled": is_debug_enabled(),
        "call_count": len(debug_tracer.call_count),
        "tracked_functions": list(debug_tracer.call_count.keys()),
        "execution_times": {
            func: {
                "avg": sum(times) / len(times),
                "total": sum(times),
                "count": len(times)
            }
            for func, times in debug_tracer.execution_times.items()
        }
    }

@router.post("/debug/statistics")
async def print_debug_statistics():
    """디버그 통계 출력"""
    try:
        debug_tracer.print_statistics()
        return {
            "message": "디버그 통계가 로그에 출력되었습니다",
            "call_count": debug_tracer.call_count,
            "total_functions": len(debug_tracer.call_count)
        }
    except Exception as e:
        logger.error(f"디버그 통계 출력 오류: {e}")
        raise HTTPException(status_code=500, detail=f"디버그 통계 출력 실패: {str(e)}")

@router.get("/api/status")
async def get_status():
    logger.info("🔄 [DEBUG] API 상태 체크 요청")
    logger.info(f"🔄 [DEBUG] kiwoom_api.running: {kiwoom_api.running}")
    logger.info(f"🔄 [DEBUG] kiwoom_api.websocket: {kiwoom_api.websocket}")
    logger.info(f"🔄 [DEBUG] kiwoom_api.websocket is not None: {kiwoom_api.websocket is not None}")
    
    use_mock = Config.KIWOOM_USE_MOCK_ACCOUNT
    return {
        "running": kiwoom_api.running,
        "websocket_connected": kiwoom_api.websocket is not None,
        "token_valid": kiwoom_api.token_manager.is_token_valid(),
        "api_rate_limit": api_rate_limiter.get_status_info(),
        "mock_mode": use_mock,
        "account_type": "모의투자" if use_mock else "실계좌",
        "real_site_url": Config.REAL_SITE_URL,
        "mock_site_url": Config.MOCK_SITE_URL,
    }

@router.get("/api/rate-limit-status")
async def get_rate_limit_status():
    """API 제한 상태 상세 조회"""
    try:
        status_info = api_rate_limiter.get_status_info()
        
        # 로그에도 현재 상태 출력
        api_rate_limiter.log_current_status()
        
        return JSONResponse(content=status_info, media_type="application/json; charset=utf-8")
        
    except Exception as e:
        logger.error(f"API 제한 상태 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="API 제한 상태 조회 중 오류가 발생했습니다.")

# 개선된 시스템 관련 API 엔드포인트들
@router.get("/api/rate-limiter/status")
async def get_api_rate_limiter_status():
    """API 제한 상태 조회"""
    try:
        status = api_rate_limiter.get_status_info()
        return status
    except Exception as e:
        logger.error(f"API 제한 상태 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="API 제한 상태 조회 중 오류가 발생했습니다.")

@router.post("/api/rate-limiter/reset")
async def reset_api_rate_limiter():
    """API 제한 상태 수동 리셋"""
    try:
        api_rate_limiter.reset_limits()
        return {"message": "API 제한 상태가 리셋되었습니다."}
    except Exception as e:
        logger.error(f"API 제한 상태 리셋 오류: {e}")
        raise HTTPException(status_code=500, detail="API 제한 상태 리셋 중 오류가 발생했습니다.")
