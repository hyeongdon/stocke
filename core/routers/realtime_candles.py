import logging
from fastapi import APIRouter

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("/api/realtime-candles/stats")
async def get_realtime_candle_stats():
    """실시간 3분봉 집계 현황 (구독 종목 수, 봉 수 등)."""
    from managers.realtime_candle_manager import realtime_candle_manager
    return realtime_candle_manager.get_stats()


@router.post("/api/realtime-candles/market-close-cleanup")
async def realtime_candle_market_close_cleanup():
    """장 종료 후 실시간 체결 구독 전체 해제 + 봉 히스토리 초기화."""
    from managers.realtime_candle_manager import realtime_candle_manager
    stats_before = realtime_candle_manager.get_stats()
    await realtime_candle_manager.on_market_close(log_prefix="[배치 장종료 정리]")
    logger.info("🧹 [API] /api/realtime-candles/market-close-cleanup 호출됨")
    return {
        "message": "실시간 구독 해제 및 봉 히스토리 초기화 완료",
        "before": stats_before,
        "after": realtime_candle_manager.get_stats(),
    }


@router.post("/api/realtime-candles/resubscribe-universe")
async def realtime_candle_resubscribe_universe():
    """MA1592 장부편입 종목 + HOLDING 포지션 실시간 구독 누락분 보정.

    서버 재시작 없이 Ma1592UniverseStore 장부와 PendingBuySignal을
    다시 읽어 미구독 종목을 즉시 구독한다.
    """
    from managers.realtime_candle_manager import realtime_candle_manager
    stats_before = realtime_candle_manager.get_stats()

    # HOLDING
    holding_codes = realtime_candle_manager._get_holding_codes()
    # PendingBuySignal + Ma1592Universe
    pending_codes = realtime_candle_manager._get_pending_signal_codes()

    all_codes = list(dict.fromkeys(holding_codes + pending_codes))
    newly_subscribed = []
    for code in all_codes:
        if not realtime_candle_manager.is_subscribed(code):
            ok = await realtime_candle_manager.subscribe(code)
            if ok:
                newly_subscribed.append(code)

    logger.info(
        f"📡 [API] resubscribe-universe — 대상 {len(all_codes)}종목, "
        f"신규구독 {len(newly_subscribed)}종목: {newly_subscribed}"
    )
    return {
        "message": "장부편입 + HOLDING 누락 구독 보정 완료",
        "target_codes": all_codes,
        "newly_subscribed": newly_subscribed,
        "before": stats_before,
        "after": realtime_candle_manager.get_stats(),
    }


@router.get("/api/realtime-candles/{stock_code}")
async def get_realtime_candles(stock_code: str, count: int = 20, period_min: int = 3):
    """
    WebSocket 실시간 체결 데이터로 집계된 N분봉 조회.
    REST API(ka10080) 없이 실시간 스트림에서 직접 생성 → API 제한 없음.

    - stock_code: 종목코드 (예: 005930)
    - count: 반환할 최근 봉 수 (기본 20)
    - period_min: 분봉 단위 (기본 3, 변경하면 서버 재시작 필요)
    """
    from managers.realtime_candle_manager import realtime_candle_manager
    code = stock_code.strip().lstrip("A")

    # 구독 중이 아니면 자동 구독 시작
    if not realtime_candle_manager.is_subscribed(code):
        await realtime_candle_manager.subscribe(code)
        return {
            "stock_code": code,
            "bars": [],
            "subscribed": True,
            "message": "실시간 구독을 시작했습니다. 잠시 후 데이터가 쌓입니다.",
        }

    bars = realtime_candle_manager.get_candles(code, count=count, include_current=True)
    return {
        "stock_code": code,
        "period_min": realtime_candle_manager.period_min,
        "bars": bars,
        "count": len(bars),
        "subscribed": True,
    }


@router.post("/api/realtime-candles/subscribe/{stock_code}")
async def subscribe_realtime_candle(stock_code: str):
    """종목 실시간 체결 구독 시작 (3분봉 집계용)."""
    from managers.realtime_candle_manager import realtime_candle_manager
    code = stock_code.strip().lstrip("A")
    ok = await realtime_candle_manager.subscribe(code)
    return {"stock_code": code, "subscribed": ok}


@router.delete("/api/realtime-candles/subscribe/{stock_code}")
async def unsubscribe_realtime_candle(stock_code: str):
    """종목 실시간 체결 구독 해제."""
    from managers.realtime_candle_manager import realtime_candle_manager
    code = stock_code.strip().lstrip("A")
    ok = await realtime_candle_manager.unsubscribe(code)
    return {"stock_code": code, "unsubscribed": ok}


# ===== 디버그 모드 제어 API =====
