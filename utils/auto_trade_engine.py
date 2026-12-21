"""자동매매 Phase 2 공통 규칙 — 스캐너·매수 실행기에서 공유."""
from __future__ import annotations

import logging
from datetime import datetime, time as dt_time, timedelta
from typing import Optional

from sqlalchemy.orm import Session

from core.config import Config
from core.models import AutoTradeSettings, SellOrder, get_auto_trade_settings_row, get_db
from utils.market_hours import auto_trade_engine_block_reason, trading_day_block_reason
from utils.datetime_kst import (
    as_kst,
    kst_date_str,
    kst_day_start_utc_naive,
    kst_today,
    utc_now_naive,
)

from utils.auto_trade_sizing import (  # noqa: F401 — 하위 호환 re-export
    DEFAULT_BREAKOUT_BUY_AMOUNT,
    DEFAULT_BREAKOUT_MAX_SLOTS,
    DEFAULT_FRACTAL_MAX_SLOTS,
    DEFAULT_FRACTAL_WATCH_SLOTS,
    DEFAULT_JONGGA_BUY_AMOUNT,
    DEFAULT_JONGGA_MAX_SLOTS,
    DEFAULT_LEGACY_MAX_SLOTS,
    DEFAULT_MA1592_MAX_SLOTS,
    DEFAULT_RWM_MAX_SLOTS,
    DEFAULT_SANGTTA_BUY_AMOUNT,
    DEFAULT_SANGTTA_MAX_SLOTS,
    buy_order_route,
    buy_price_skip_reason,
    cap_buy_amount_by_cash,
    cash_reserve_pct,
    compute_buy_amount,
    compute_investable_cash,
    compute_quantity,
    deposit_pct_to_won,
    effective_breakout_buy_amount,
    effective_breakout_max_slots,
    effective_fractal_max_slots,
    effective_fractal_watch_slots,
    effective_jongga_buy_amount,
    effective_jongga_max_slots,
    effective_legacy_max_slots,
    effective_ma1592_max_slots,
    effective_min_change_rate,
    effective_rwm_max_slots,
    effective_sangtta_buy_amount,
    effective_sangtta_max_slots,
    is_deposit_pct_buy_unit,
    jongga_total_buy_amount,
    normalize_pyramid_amounts,
    order_params,
    passes_buy_price_conditions,
    resolve_buy_amount_won,
)
from utils.strategy_slots import (  # noqa: F401 — 하위 호환 re-export
    IN_FLIGHT_BUY_ORDERED_MINUTES,
    STALE_BUY_ORDERED_MINUTES,
    STALE_WATCHING_HOURS,
    _count_strategy_slots,
    _normalize_strategy_key,
    allows_strategy_new_buy,
    classify_breakout_wait_kind,
    count_open_position_slots,
    describe_open_position_slots,
    in_trade_hours,
    is_breakout_watching_reason,
    is_max_concurrent_positions_reached,
    is_strategy_slot_available,
    max_concurrent_positions_limit,
    parse_signal_meta,
    prune_stale_buy_slot_reservations,
)
from utils.breakout_signals import (  # noqa: F401 — 하위 호환 re-export
    BREAKOUT_BAR_INTERVAL,
    DEFAULT_BREAKOUT_HOLD_EXPIRE_BARS,
    DEFAULT_BREAKOUT_HOLD_RSI_MIN,
    DEFAULT_BREAKOUT_RSI_PERIOD,
    LEGACY_RSI_PERIOD,
    SANGTTA_CHANGE_MAX,
    SANGTTA_CHANGE_MIN,
    SANGTTA_MAX_MARKET_CAP_EOK,
    SANGTTA_OPEN_RISE_MIN_PCT,
    SANGTTA_UPPER_LIMIT_MULT,
    _bar_ma20_signal,
    _breakout_apply_program_gate,
    _breakout_entry_flags,
    _breakout_entry_soft_streak,
    _breakout_gate_checks,
    _breakout_hold_armed,
    _breakout_pullback_cap,
    _gate_check,
    _implied_prev_close,
    _level_before_bar,
    _session_high_from_minute_bars,
    clear_breakout_entry_soft_streak,
    clear_breakout_entry_state,
    clear_breakout_hold_armed,
    compute_legacy_rsi14,
    compute_rsi_series,
    estimate_upper_limit_price,
    evaluate_oversold_breakout_from_ctx,
    evaluate_sangtta_breakout_from_ctx,
    get_breakout_entry_soft_streak,
    get_breakout_hold_armed,
    resolve_breakout_hold_from_minute_bars,
    resolve_breakout_level_from_minute_bars,
    resolve_breakout_ma20_grace_from_minute_bars,
    sangtta_band_bounds,
    update_breakout_entry_soft_streak,
)
from utils.entry_gate import (  # noqa: F401 — 하위 호환 re-export
    VWAP_BAR_INTERVAL,
    _compute_vwap,
    _eval_ema_fractal_pullback,
    _eval_jongga,
    _eval_legacy_momentum,
    _eval_ma1592_hold,
    _eval_ma1592_scale_leg,
    _eval_oversold_breakout,
    _eval_sangtta_breakout,
    _load_daily_gate_bars,
    check_entry_gate,
    evaluate_gate_pack,
    fetch_entry_gate_context,
)

logger = logging.getLogger(__name__)


def has_buy_conditions(settings: AutoTradeSettings) -> bool:
    return (
        (
            bool(getattr(settings, "use_legacy", True))
            and (
                bool(settings.buy_below_price)
                or effective_min_change_rate(settings) is not None
            )
        )
        or bool(getattr(settings, "use_sangtta", True))
        or bool(
            getattr(settings, "use_breakout", False)
            and getattr(settings, "breakout_condition_names", None)
        )
        or bool(getattr(settings, "use_jongga", False))
        or bool(
            getattr(settings, "use_fractal", False)
            and getattr(settings, "fractal_condition_names", None)
        )
        or bool(getattr(settings, "use_ma1592", False))
        or bool(getattr(settings, "use_rwm_bowl", False))
    )


def new_buy_block_reason(
    settings: Optional[AutoTradeSettings],
    now: Optional[datetime] = None,
) -> Optional[str]:
    """신규 매수가 막힌 이유(스캐너 전역 게이트). None이면 최소 1개 전략이 매수 가능.

    레거시·상따·돌파 중 하나라도 시간창이면 스캔을 돌리고,
    종목/신호 단위에서 전략별 시간창을 다시 검사한다.
    """
    if not settings:
        return "자동매매 설정 없음"
    now = as_kst(now)

    off_day = trading_day_block_reason(now)
    if off_day:
        return off_day

    if now.weekday() < 5 and getattr(settings, "liquidate_before_close", False):
        try:
            liq = getattr(settings, "liquidate_time", None) or "15:10"
            lh, lm = map(int, str(liq).split(":"))
            if now.time() >= dt_time(lh, lm):
                return f"장마감 청산 시각({liq}) 이후 — 신규 매수 중단"
        except Exception:
            pass

    if getattr(Config, "ALLOW_OUT_OF_MARKET_TRADING", False):
        return None

    from utils.market_hours import any_strategy_buy_window_open, linked_trading_session_window_str

    if any_strategy_buy_window_open(settings, now):
        return None

    legacy = f"{settings.trade_start_time or '10:00'}~{settings.trade_end_time or '15:20'}"
    sang = (
        f"{getattr(settings, 'sangtta_trade_start_time', None) or '09:05'}"
        f"~{getattr(settings, 'sangtta_trade_end_time', None) or '11:00'}"
    )
    parts = []
    if getattr(settings, "use_legacy", True):
        parts.append(f"레거시 {legacy}")
    if getattr(settings, "use_sangtta", True):
        parts.append(f"상따 {sang}")
    if getattr(settings, "use_breakout", False) or str(
        getattr(settings, "breakout_condition_names", None) or ""
    ).strip():
        br = (
            f"{getattr(settings, 'breakout_trade_start_time', None) or '11:00'}"
            f"~{getattr(settings, 'breakout_trade_end_time', None) or '14:30'}"
        )
        parts.append(f"돌파 {br}")
    if getattr(settings, "use_jongga", False):
        from utils.jongga_engine import jongga_buy_window_end

        jg = (
            f"{getattr(settings, 'jongga_trade_start_time', None) or '14:30'}"
            f"~{jongga_buy_window_end(settings)}"
        )
        parts.append(f"종가배팅 {jg}")
    if getattr(settings, "use_fractal", False) or str(
        getattr(settings, "fractal_condition_names", None) or ""
    ).strip():
        fr = (
            f"{getattr(settings, 'fractal_trade_start_time', None) or '09:20'}"
            f"~{getattr(settings, 'fractal_trade_end_time', None) or '14:50'}"
        )
        parts.append(f"프랙탈 {fr}")
    if getattr(settings, "use_ma1592", False):
        m15 = (
            f"{getattr(settings, 'ma1592_trade_start_time', None) or '09:10'}"
            f"~{getattr(settings, 'ma1592_trade_end_time', None) or '15:15'}"
        )
        parts.append(f"15/92 {m15}")
    if getattr(settings, "use_rwm_bowl", False):
        rwm = (
            f"{getattr(settings, 'rwm_pb_start', None) or '09:06'}"
            f"~{getattr(settings, 'rwm_pb_end', None) or '14:30'}"
        )
        parts.append(f"RWM밥그릇 {rwm}")
    if not parts:
        parts.append("활성 전략 없음")
    engine = linked_trading_session_window_str(settings, now)
    return f"모든 전략 매매시간 외 ({', '.join(parts)} · 엔진 {engine})"


def allows_new_buy(settings: Optional[AutoTradeSettings], now: Optional[datetime] = None) -> bool:
    """신규 매수 허용 — 전략 중 하나라도 시간창이며 장마감 청산 시각 이전."""
    return new_buy_block_reason(settings, now) is None


def get_auto_trade_settings_sync() -> Optional[AutoTradeSettings]:
    """세션 판단용 — 캐시 없이 DB 최신 설정."""
    for db in get_db():
        return get_auto_trade_settings_row(db)
    return None


def auto_trade_engines_allowed(now: Optional[datetime] = None) -> tuple[bool, Optional[str]]:
    """스캐너·매수 실행기 기동/스캔 허용 여부. (허용, 차단 사유)"""
    settings = get_auto_trade_settings_sync()
    block = auto_trade_engine_block_reason(settings, now)
    return (block is None, block)


def get_today_realized_pnl() -> int:
    start = kst_day_start_utc_naive()
    end = kst_day_start_utc_naive(kst_today() + timedelta(days=1))
    total = 0
    for db in get_db():
        session: Session = db
        rows = session.query(SellOrder).filter(
            SellOrder.status == "COMPLETED",
            SellOrder.completed_at >= start,
            SellOrder.completed_at < end,
        ).all()
        total = sum(int(r.profit_loss or 0) for r in rows)
        break
    return total


def _daily_limit_halted(
    pnl: int,
    loss_limit: Optional[int],
    profit_target: Optional[int],
) -> bool:
    if loss_limit is not None and pnl <= int(loss_limit):
        return True
    if profit_target is not None and pnl >= int(profit_target):
        return True
    return False


def check_daily_limits(settings: AutoTradeSettings) -> Optional[str]:
    """일일 손실/이익 한도 초과 시 사유 문자열, 아니면 None."""
    pnl = get_today_realized_pnl()
    loss_limit = settings.daily_loss_limit
    if loss_limit is not None and pnl <= int(loss_limit):
        return f"일일 손실 한도 도달: {pnl:,}원 (한도 {int(loss_limit):,}원)"
    profit_target = settings.daily_profit_target
    if profit_target is not None and pnl >= int(profit_target):
        return f"일일 이익 목표 달성: {pnl:,}원 (목표 {int(profit_target):,}원)"
    return None


# 일일 한도 킬스위치 잔존 표시 — 한도만 먼저 완화해 저장한 뒤에도 재개 가능
_daily_limit_halt_reason: Optional[str] = None
_daily_limit_halt_day: Optional[str] = None


def mark_daily_limit_halt(reason: str) -> None:
    global _daily_limit_halt_reason, _daily_limit_halt_day
    _daily_limit_halt_reason = reason
    _daily_limit_halt_day = kst_date_str()


def clear_daily_limit_halt() -> None:
    global _daily_limit_halt_reason, _daily_limit_halt_day
    _daily_limit_halt_reason = None
    _daily_limit_halt_day = None


def is_daily_limit_halt_pending() -> bool:
    """당일 일일 한도 중단 플래그가 남아 있으면 True."""
    if not _daily_limit_halt_reason:
        return False
    if _daily_limit_halt_day and _daily_limit_halt_day != kst_date_str():
        clear_daily_limit_halt()
        return False
    return True


def should_resume_after_daily_limit_change(
    *,
    old_loss_limit: Optional[int],
    old_profit_target: Optional[int],
    new_loss_limit: Optional[int],
    new_profit_target: Optional[int],
    pnl: int,
    currently_enabled: bool,
) -> bool:
    """일일 한도 완화·잔존 OFF 상태에서 자동매매 재개 여부.

    - 한도 값 변경으로 당일 손익이 다시 허용되면 True
    - 한도는 이미 완화됐는데 is_enabled만 OFF인 잔존(킬스위치 플래그)도 True
    - 수동 OFF(한도 미도달·플래그 없음)는 False
    """
    if currently_enabled:
        clear_daily_limit_halt()
        return False
    still_halted = _daily_limit_halted(pnl, new_loss_limit, new_profit_target)
    if still_halted:
        return False

    limits_changed = (
        old_loss_limit != new_loss_limit or old_profit_target != new_profit_target
    )
    if limits_changed:
        was_halted = _daily_limit_halted(pnl, old_loss_limit, old_profit_target)
        if was_halted:
            return True

    # 한도 저장은 이미 반영됐고 OFF만 남은 경우 (재저장·서버 재시작 후 등)
    if is_daily_limit_halt_pending():
        return True

    # 플래그 없이 남은 잔존: 현재 한도로는 OK인데, 당일 실현손실이
    # 현재 손실한도보다 타이트한 구간에서 막혔을 법한 경우
    # 예) 한도 -34만·실현 -23만 → 예전에 -20만 한도로 끊긴 뒤 한도만 올린 상태
    if (
        new_loss_limit is not None
        and pnl < 0
        and pnl > int(new_loss_limit)
        and old_loss_limit == new_loss_limit
    ):
        # 손실한도가 음수이고, 실현손실이 한도의 절반 이상이면 한도중단 잔존으로 간주
        limit_abs = abs(int(new_loss_limit))
        if limit_abs > 0 and abs(pnl) >= limit_abs * 0.5:
            return True

    return False


def disable_auto_trade(reason: str) -> bool:
    """신규 매수 중단(is_enabled=False). 손절 모니터는 유지해야 한다.

    Returns:
        DB에서 실제로 OFF로 바꿨으면 True.
    """
    changed = False
    if "일일 손실" in reason or "일일 이익" in reason:
        mark_daily_limit_halt(reason)
    for db in get_db():
        session: Session = db
        settings = get_auto_trade_settings_row(session)
        if settings and settings.is_enabled:
            settings.is_enabled = False
            settings.updated_at = utc_now_naive()
            session.commit()
            changed = True
            logger.warning(
                f"🛑 [AUTO_TRADE] 자동매매 OFF — {reason} "
                "(신규 매수 중단 · 손절/익절 모니터는 유지)"
            )
        break
    return changed
