"""손절/청산 공용 헬퍼 — 매도 사유 우선순위·잔여수량·매수 직후 유예·중복 HOLDING 정리."""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Dict, List, Optional
from sqlalchemy.orm import Session
from api.kiwoom_api import KiwoomAPI
from core.models import Position, SellOrder
from core.config import Config
from utils.datetime_kst import utc_now_naive
from utils.sell_reason_labels import coarse_position_status, sell_reason_ko

logger = logging.getLogger(__name__)


def _sell_reason_display(reason: Optional[str], sell=None, *, detail: Optional[str] = None) -> str:
    """활동 로그·주문 메시지용 한글 매도 사유."""
    pl = getattr(sell, "profit_loss", None) if sell is not None else None
    rate = getattr(sell, "profit_loss_rate", None) if sell is not None else None
    det = detail if detail is not None else (
        getattr(sell, "sell_reason_detail", None) if sell is not None else None
    )
    return sell_reason_ko(reason, profit_loss=pl, profit_loss_rate=rate, detail=det)


def _sell_price_tag(sell, pos=None) -> str:
    from utils.position_sell_backfill import effective_sell_price, _infer_sell_price

    fallback = _infer_sell_price(pos) if pos is not None else None
    px = effective_sell_price(
        sell,
        buy_price=getattr(pos, "buy_price", None) if pos is not None else None,
        fallback_price=fallback,
    )
    return f" @ {int(px):,}원" if px else ""


# 청산 사유 우선순위 (낮을수록 긴급). TAKE_PROFIT > TRAILING 등 하위 주문 덮어쓰기용.
SELL_REASON_PRIORITY = {
    "MARKET_CLOSE": 0,
    "EOD": 0,
    "TAKE_PROFIT": 1,
    "TP1_HIGH": 1,
    "TP1_GAP": 1,
    "TP1_FALLBACK": 1,
    "MAX_HOLD": 1,
    "STOP_LOSS": 2,
    "STOP_MA_DC_WIDEN": 2,
    "STOP_MA_DC_CRASH": 2,
    "STOP_MA_TRAIL": 2,
    "STOP_MA_CRASH": 2,
    "STOP_PCT": 2,
    "STOP_3M_BEARISH_BELOW_MA15": 2,
    "PROFIT_LOCK": 3,
    "TRAILING": 4,
    "MANUAL": 5,
}
STALE_SELL_ORDER_MINUTES = 15

# 가격 손절·트레일 없이 전략 자체 매도 규칙만 쓰는 전략 → 화면 표시 문구
NO_STOP_STRATEGIES = {
    "rsi_ladder": "손절 없음 · 사다리 매도 규칙 (+15% 무장 후 MA10/15/20 단계 매도)",
}
NO_STOP_EXIT_KEYS = (
    "stop_loss_rate",
    "stop_loss_price_pct",
    "effective_stop_price",
    "effective_stop_reason",
    "stop_distance_pct",
    "trailing_start_rate",
    "trailing_start_price",
    "trailing_floor_price",
    "trailing_stop_pct",
    "take_profit_price",
    "take_profit_rate",
    "take_profit_rate_setting",
)


def _strategy_key_name(strategy_key: Optional[str]) -> str:
    """전략 키를 비교하기 쉬운 소문자 형식으로 정규화한다."""
    return (strategy_key or "").strip().lower()


def is_sell_qty_shortage_error(msg: Optional[str]) -> bool:
    """키움 모의/실전: 매도가능수량 부족 (이미 체결·중복 주문 포함)."""
    text = str(msg or "")
    return "800033" in text or "매도가능수량이 부족" in text


def effective_sellable_qty(
    acct_qty: int,
    sellable_field: Optional[int] = None,
    locked_qty: int = 0,
) -> int:
    """실제 매도 가능 수량. 필드가 있으면 min(보유, 필드), 없으면 보유-미체결잠금."""
    acct = max(0, int(acct_qty or 0))
    locked = max(0, int(locked_qty or 0))
    if sellable_field is not None:
        return max(0, min(acct, int(sellable_field)))
    return max(0, acct - locked)


def completed_sell_quantity(session: Session, position_id: int) -> int:
    """Return the cumulative completed sell quantity for one position."""
    rows = session.query(SellOrder).filter(
        SellOrder.position_id == position_id,
        SellOrder.status == "COMPLETED",
    ).all()
    return sum(int(row.sell_quantity or 0) for row in rows)


def remaining_position_quantity(session: Session, position: Position) -> int:
    """Return open quantity after subtracting previously completed sells."""
    total = int(position.buy_quantity or 0)
    return max(0, total - completed_sell_quantity(session, int(position.id)))


def is_unfilled_sell_side(item: Optional[dict]) -> bool:
    """ka10075 한 건이 매도 미체결인지."""
    if not item:
        return False
    io = str(item.get("io_tp_nm") or "")
    trde = str(item.get("trde_tp") or "")
    if "매수" in io or trde in ("2", "매수"):
        return False
    if "매도" in io or trde in ("1", "매도"):
        return True
    return True


def classify_breakout_structure(
    current_price: int,
    level_price: int,
    soft_pct: float,
    hard_pct: float,
) -> str:
    """돌파 레벨 이탈 강도: HARD | SOFT | NONE."""
    if current_price <= 0 or level_price <= 0:
        return "NONE"
    hard_line = level_price * (1 - abs(float(hard_pct)) / 100.0)
    soft_line = level_price * (1 - abs(float(soft_pct)) / 100.0)
    if current_price <= hard_line:
        return "HARD"
    if current_price <= soft_line:
        return "SOFT"
    return "NONE"


def _buy_age_seconds(pos: Position, *, now: Optional[datetime] = None) -> Optional[float]:
    """매수 후 경과 초(UTC naive buy_time 기준). buy_time 없으면 None."""
    if not pos.buy_time:
        return None
    bt = pos.buy_time
    if bt.tzinfo is not None:
        bt = bt.astimezone(timezone.utc).replace(tzinfo=None)
    ref = now or utc_now_naive()
    if ref.tzinfo is not None:
        ref = ref.astimezone(timezone.utc).replace(tzinfo=None)
    return (ref - bt).total_seconds()


def _within_buy_settle_grace(
    pos: Position,
    *,
    grace_seconds: Optional[int] = None,
    now: Optional[datetime] = None,
) -> bool:
    """매수 직후 잔고 반영 유예 구간이면 True (가짜 계좌청산 방지)."""
    grace = grace_seconds if grace_seconds is not None else int(
        getattr(Config, "BUY_SETTLE_GRACE_SECONDS", 300) or 300
    )
    if grace <= 0:
        return False
    age = _buy_age_seconds(pos, now=now)
    if age is None:
        return False
    return age < grace


def _required_missing_confirms() -> int:
    return max(1, int(getattr(Config, "BUY_SETTLE_MISSING_CONFIRMS", 3) or 3))


def _holding_rows_for_code(session: Session, stock_code: str) -> List[Position]:
    code = KiwoomAPI.normalize_stock_code(stock_code)
    if not code:
        return []
    return [
        p for p in session.query(Position).filter(Position.status == "HOLDING").all()
        if KiwoomAPI.normalize_stock_code(p.stock_code) == code
    ]


def _collapse_duplicate_holdings(session: Session) -> int:
    """같은 종목 HOLDING 중복 — 최신 buy_time 1건만 유지, 나머지는 청산 상태로 정리."""
    from collections import defaultdict

    groups: Dict[str, List[Position]] = defaultdict(list)
    for pos in session.query(Position).filter(Position.status == "HOLDING").all():
        code = KiwoomAPI.normalize_stock_code(pos.stock_code)
        if code:
            groups[code].append(pos)

    collapsed = 0
    for code, rows in groups.items():
        if len(rows) <= 1:
            continue
        rows.sort(key=lambda p: p.buy_time or datetime.min, reverse=True)
        keep = rows[0]
        for dup in rows[1:]:
            last_done = session.query(SellOrder).filter(
                SellOrder.position_id == dup.id,
                SellOrder.status == "COMPLETED",
            ).order_by(SellOrder.completed_at.desc()).first()
            dup.status = (
                coarse_position_status(last_done.sell_reason)
                if last_done else "DUPLICATE_HOLDING"
            )
            dup.sell_time = (last_done.completed_at if last_done else utc_now_naive())
            logger.warning(
                f"🛡️ [RECONCILE] 중복 HOLDING 정리 — {dup.stock_name} "
                f"#{dup.id} → {dup.status} (유지 #{keep.id})"
            )
            collapsed += 1
    if collapsed:
        session.flush()
    return collapsed


def _sell_reason_rank(reason: Optional[str]) -> int:
    return SELL_REASON_PRIORITY.get(reason or "", 9)
