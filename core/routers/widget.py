import logging
import hmac
from fastapi import APIRouter, HTTPException, Header
from typing import Optional
from core.models import Position, get_auto_trade_settings_row, get_db
from core.config import Config
from utils.auto_trade_activity_log import activity_log, merge_activity_events
from utils.datetime_kst import kst_now_iso

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("/api/widget-summary")
async def get_widget_summary(
    authorization: Optional[str] = Header(default=None),
):
    """iOS 위젯 전용 읽기 전용 요약."""
    configured = Config.STOCKE_WIDGET_TOKEN.strip()
    if not configured:
        raise HTTPException(status_code=503, detail="위젯 토큰이 설정되지 않았습니다")

    scheme, _, supplied = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not supplied or not hmac.compare_digest(supplied.strip(), configured):
        raise HTTPException(status_code=401, detail="인증에 실패했습니다")

    positions = []
    settings = None
    for db in get_db():
        session = db
        settings = get_auto_trade_settings_row(session)
        positions = (
            session.query(Position)
            .filter(Position.status == "HOLDING")
            .order_by(Position.buy_time.desc())
            .limit(100)
            .all()
        )
        break

    unrealized_pnl = sum(int(p.current_profit_loss or 0) for p in positions)
    eval_amount = sum(
        int(p.current_price or p.buy_price or 0) * int(p.buy_quantity or 0)
        for p in positions
    )
    buy_amount = sum(
        int(p.actual_buy_amount or p.buy_amount or p.buy_price * p.buy_quantity or 0)
        for p in positions
    )
    pnl_rate = (unrealized_pnl / buy_amount * 100) if buy_amount else 0.0

    running = bool(settings and settings.is_enabled)
    recent_events = merge_activity_events(activity_log.get_recent(20), 20)
    recent_message = ""
    if recent_events:
        recent_message = str(recent_events[0].get("message") or "")

    daily_williams_signals = []
    try:
        from utils.condition_code_sets import DAILY_WILLIAMS
        from utils.fundamental_mart_store import list_latest

        daily_williams = await DAILY_WILLIAMS.get_codes()
        codes = sorted(daily_williams.get("codes") or [])
        if codes:
            result = list_latest(
                limit=10,
                offset=0,
                sort_by="market_cap",
                sort_desc=True,
                stock_codes=codes,
            )
            daily_williams_signals = [
                {
                    "stock_code": str(item.get("stock_code") or "").zfill(6),
                    "stock_name": str(item.get("stock_name") or ""),
                }
                for item in (result.get("items") or [])
                if item.get("stock_code")
            ][:10]
    except Exception as e:
        logger.warning("위젯 일봉윌리암 종목 조회 실패: %s", e)

    return {
        "position_count": len(positions),
        "evaluation_amount": eval_amount,
        "buy_amount": buy_amount,
        "unrealized_pnl": unrealized_pnl,
        "unrealized_pnl_rate": round(pnl_rate, 2),
        "auto_trade_enabled": running,
        "mock_mode": Config.KIWOOM_USE_MOCK_ACCOUNT,
        "recent_message": recent_message,
        "daily_williams_signals": daily_williams_signals,
        "timestamp": kst_now_iso(),
    }
