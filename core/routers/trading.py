import logging
from fastapi import APIRouter, HTTPException
from typing import Dict, List, Optional
from datetime import datetime
from core.models import (
    AutoTradeSettings,
    PendingBuySignal,
    PositionBuyFill,
    get_auto_trade_settings_row,
    get_db,
)
from sqlalchemy.orm import Session
from pydantic import BaseModel
from core.config import Config, get_account_mode
from api.api_rate_limiter import api_rate_limiter
from managers.buy_order_executor import buy_order_executor
from managers.stop_loss_manager import stop_loss_manager
from managers.auto_trade_scanner import auto_trade_scanner
from utils.auto_trade_engine import (
    allows_new_buy,
    check_daily_limits,
    get_today_realized_pnl,
    has_buy_conditions,
    in_trade_hours,
    new_buy_block_reason,
    should_resume_after_daily_limit_change,
)
from utils.market_hours import (
    in_linked_trading_session,
    is_krx_trading_day,
    is_stop_loss_monitoring_session,
    linked_trading_session_window_str,
    stop_loss_monitoring_window_str,
    trading_day_block_reason,
)
from utils.auto_trade_activity_log import activity_log, log_activity, merge_activity_events
from utils.datetime_kst import kst_now_iso, kst_today, utc_naive_to_api_iso
from core.app_context import apply_auto_trade_state, kiwoom_api

logger = logging.getLogger(__name__)
router = APIRouter()


class TradingSettingsRequest(BaseModel):
    is_enabled: bool
    max_invest_amount: int
    stop_loss_rate: float
    take_profit_rate: float
    # 고급 설정 (모두 선택적 — 미전달 시 기존값 유지)
    watchlist_codes: Optional[str] = None
    screener_condition_names: Optional[str] = None
    screener_verify_condition_names: Optional[str] = None
    use_sangtta: Optional[bool] = None
    sangtta_condition_names: Optional[str] = None
    sangtta_verify_condition_names: Optional[str] = None
    sangtta_max_slots: Optional[int] = None
    sangtta_buy_amount: Optional[int] = None
    sangtta_buy_deposit_pct: Optional[float] = None
    sangtta_trade_start_time: Optional[str] = None
    sangtta_trade_end_time: Optional[str] = None
    sangtta_change_min: Optional[float] = None
    sangtta_change_max: Optional[float] = None
    limit_break_soft_pct: Optional[float] = None
    limit_break_hard_pct: Optional[float] = None
    sharp_drop_soft_pct: Optional[float] = None
    sharp_drop_hard_pct: Optional[float] = None
    soft_confirm_polls: Optional[int] = None
    use_breakout: Optional[bool] = None
    breakout_condition_names: Optional[str] = None
    breakout_verify_condition_names: Optional[str] = None
    breakout_max_slots: Optional[int] = None
    breakout_buy_amount: Optional[int] = None
    breakout_buy_deposit_pct: Optional[float] = None
    breakout_trade_start_time: Optional[str] = None
    breakout_trade_end_time: Optional[str] = None
    breakout_level_mode: Optional[str] = None
    breakout_n_day: Optional[int] = None
    breakout_vol_mult: Optional[float] = None
    breakout_body_pct: Optional[float] = None
    breakout_range_mult: Optional[float] = None
    breakout_require_ma20_cross: Optional[bool] = None  # MA20 필터 ON/OFF
    breakout_ma20_mode: Optional[str] = None  # above|cross
    # 돌파봉 포함 N봉(5분). 3=돌파+후속2, 1=유예없음. 대기=보류(FAILED 아님)
    breakout_ma20_grace_bars: Optional[int] = None
    breakout_max_change_pct: Optional[float] = None
    breakout_stop_loss_pct: Optional[float] = None
    breakout_trailing_start_pct: Optional[float] = None
    breakout_trailing_pct: Optional[float] = None
    struct_break_soft_pct: Optional[float] = None
    struct_break_hard_pct: Optional[float] = None
    breakout_entry_hard: Optional[bool] = None
    breakout_entry_soft: Optional[bool] = None
    breakout_entry_soft_polls: Optional[int] = None
    breakout_entry_hold: Optional[bool] = None
    breakout_hold_expire_bars: Optional[int] = None
    breakout_hold_rsi_min: Optional[float] = None
    breakout_rsi_period: Optional[int] = None
    # 5분 게이트 통과 종목만 ka90008. True=최근 N칸 중 M칸 이상 프로그램 순매수
    breakout_require_program_net: Optional[bool] = None
    breakout_program_lookback: Optional[int] = None  # N칸(1분), 기본 5
    breakout_program_min_buy: Optional[int] = None  # M칸 순매수, 기본 3
    use_jongga: Optional[bool] = None
    jongga_max_slots: Optional[int] = None
    jongga_buy_amount: Optional[int] = None
    jongga_buy_deposit_pct: Optional[float] = None
    jongga_trade_start_time: Optional[str] = None
    jongga_pick_end_time: Optional[str] = None
    jongga_trade_end_time: Optional[str] = None
    jongga_rank_limit: Optional[int] = None
    jongga_stop_loss_pct: Optional[float] = None
    jongga_trailing_start_pct: Optional[float] = None
    jongga_trailing_pct: Optional[float] = None
    jongga_w_pullback: Optional[float] = None
    jongga_w_amount: Optional[float] = None
    jongga_w_change: Optional[float] = None
    jongga_pig_split: Optional[bool] = None
    jongga_leg1_pct: Optional[float] = None
    jongga_leg2_pct: Optional[float] = None
    jongga_leg3_pct: Optional[float] = None
    jongga_leg2_start_time: Optional[str] = None
    jongga_leg3_start_time: Optional[str] = None
    jongga_leg3_end_time: Optional[str] = None
    jongga_avg_down_pct: Optional[float] = None
    jongga_pig_bid_ask_ratio: Optional[float] = None
    jongga_pig_levels: Optional[int] = None
    use_fractal: Optional[bool] = None
    fractal_condition_names: Optional[str] = None
    fractal_verify_condition_names: Optional[str] = None
    fractal_max_slots: Optional[int] = None
    fractal_watch_slots: Optional[int] = None
    fractal_trade_start_time: Optional[str] = None
    fractal_trade_end_time: Optional[str] = None
    fractal_risk_pct: Optional[float] = None
    fractal_qty_cap: Optional[int] = None
    fractal_rr: Optional[float] = None
    fractal_stop_ema: Optional[int] = None
    fractal_stop_tick_buffer: Optional[int] = None
    fractal_watching_timeout_min: Optional[int] = None
    fractal_liquidate_before_close: Optional[bool] = None
    fractal_liquidate_time: Optional[str] = None
    fractal_invalidation_100ema: Optional[bool] = None
    use_ma1592: Optional[bool] = None
    ma1592_condition_names: Optional[str] = None
    ma1592_max_slots: Optional[int] = None
    ma1592_l1_limit: Optional[int] = None
    ma1592_ma_source: Optional[str] = None
    ma1592_require_ma_slope_up: Optional[bool] = None
    ma1592_min_trading_value: Optional[int] = None
    ma1592_hold_bars: Optional[int] = None
    ma1592_break_before_entry_pct: Optional[float] = None
    ma1592_touch_buffer_pct: Optional[float] = None
    ma1592_require_bullish_candle: Optional[bool] = None
    ma1592_prev_high_lookback_days: Optional[int] = None
    ma1592_tp1_frac: Optional[float] = None
    ma1592_take_profit_pct: Optional[float] = None
    ma1592_stop_pct: Optional[float] = None
    ma1592_hard_break_pct: Optional[float] = None
    ma1592_large_break_pct: Optional[float] = None
    ma1592_trail_pct: Optional[float] = None
    ma1592_impulse_min_pct: Optional[float] = None
    ma1592_crash_pct: Optional[float] = None
    ma1592_crash_bars: Optional[int] = None
    ma1592_setup_expire_days: Optional[int] = None
    ma1592_max_hold_days: Optional[int] = None
    ma1592_flatten_eod: Optional[bool] = None
    ma1592_risk_per_trade_pct: Optional[float] = None
    ma1592_max_invest_amount: Optional[int] = None
    ma1592_trade_start_time: Optional[str] = None
    ma1592_trade_end_time: Optional[str] = None
    ma1592_hold_mode: Optional[str] = None
    ma1592_exec_tf: Optional[str] = None
    ma1592_entry_trigger: Optional[str] = None
    ma1592_price_lead_near_pct: Optional[float] = None
    ma1592_price_lead_far_pct: Optional[float] = None
    ma1592_ledger_purge_tf: Optional[str] = None
    ma1592_leg1_pct: Optional[float] = None
    ma1592_leg2_pct: Optional[float] = None
    ma1592_leg3_pct: Optional[float] = None
    ma1592_scale_gap_pct: Optional[float] = None
    ma1592_scale_hold_bars: Optional[int] = None
    market_risk_block_ma1592: Optional[bool] = None
    market_surge_block_ma1592: Optional[bool] = None
    use_rwm_bowl: Optional[bool] = None
    rwm_condition_names: Optional[str] = None
    rwm_manual_codes: Optional[str] = None
    rwm_max_slots: Optional[int] = None
    rwm_max_new_per_day: Optional[int] = None
    rwm_risk_per_trade_pct: Optional[float] = None
    rwm_max_position_pct: Optional[float] = None
    rwm_max_invest_amount: Optional[int] = None
    rwm_rsi_os_weekly: Optional[float] = None
    rwm_rsi_os_daily: Optional[float] = None
    rwm_rsi_pair_days: Optional[int] = None
    rwm_bowl_lookback: Optional[int] = None
    rwm_gc_fresh_days: Optional[int] = None
    rwm_near_gap_pct: Optional[float] = None
    rwm_ma60_slope_min_pct: Optional[float] = None
    rwm_m_fresh_days: Optional[int] = None
    rwm_pb_start: Optional[str] = None
    rwm_pb_end: Optional[str] = None
    rwm_max_entry_above_pct: Optional[float] = None
    rwm_intraday_hard_buf_pct: Optional[float] = None
    rwm_max_hold_days: Optional[int] = None
    rwm_manual_daily_report: Optional[bool] = None
    rwm_params: Optional[str] = None
    market_risk_block_rwm_bowl: Optional[bool] = None
    market_surge_block_rwm_bowl: Optional[bool] = None
    include_leverage: Optional[bool] = None
    include_inverse: Optional[bool] = None
    include_double_inverse: Optional[bool] = None
    buy_below_price: Optional[int] = None
    min_change_rate_buy: Optional[float] = None
    trailing_stop_pct: Optional[float] = None
    atr_mult_stop: Optional[float] = None
    atr_mult_trail: Optional[float] = None
    atr_period: Optional[int] = None
    profit_lock_trigger: Optional[float] = None
    profit_lock_floor: Optional[float] = None
    use_entry_gate: Optional[bool] = None
    require_above_open: Optional[bool] = None
    require_above_vwap: Optional[bool] = None
    day_position_min: Optional[float] = None
    day_position_max: Optional[float] = None
    volume_ratio_min: Optional[float] = None
    legacy_rsi_min: Optional[float] = None
    legacy_rsi_max: Optional[float] = None
    legacy_max_slots: Optional[int] = None
    use_legacy: Optional[bool] = None
    legacy_ema_exit_enabled: Optional[bool] = None
    legacy_ema_exit_period: Optional[int] = None
    legacy_ema_exit_soft_min: Optional[int] = None
    legacy_ema_exit_band_pct: Optional[float] = None
    sizing_method: Optional[str] = None
    buy_amount_unit: Optional[str] = None
    initial_min_amount: Optional[int] = None
    initial_max_amount: Optional[int] = None
    initial_min_deposit_pct: Optional[float] = None
    initial_max_deposit_pct: Optional[float] = None
    signal_min_threshold: Optional[float] = None
    signal_max_threshold: Optional[float] = None
    add_buy_amount: Optional[int] = None
    add_buy_deposit_pct: Optional[float] = None
    add_buy_trigger: Optional[float] = None
    manual_avg_down_pct: Optional[float] = None
    max_concurrent_positions: Optional[int] = None
    cash_reserve_pct: Optional[float] = None
    max_daily_buys: Optional[int] = None
    daily_loss_limit: Optional[int] = None
    daily_profit_target: Optional[int] = None
    market_risk_enabled: Optional[bool] = None
    market_risk_index: Optional[str] = None
    market_risk_change_pct: Optional[float] = None
    market_risk_max_buys_per_strategy: Optional[int] = None
    market_risk_block_legacy: Optional[bool] = None
    market_risk_block_sangtta: Optional[bool] = None
    market_risk_block_breakout: Optional[bool] = None
    market_risk_block_jongga: Optional[bool] = None
    market_risk_block_fractal: Optional[bool] = None
    market_surge_enabled: Optional[bool] = None
    market_surge_index: Optional[str] = None
    market_surge_change_pct: Optional[float] = None
    market_surge_max_buys_per_strategy: Optional[int] = None
    market_surge_block_legacy: Optional[bool] = None
    market_surge_block_sangtta: Optional[bool] = None
    market_surge_block_breakout: Optional[bool] = None
    market_surge_block_jongga: Optional[bool] = None
    market_surge_block_fractal: Optional[bool] = None
    crash_sync_block_enabled: Optional[bool] = None
    crash_sync_index_pct: Optional[float] = None
    crash_sync_error_pct: Optional[float] = None
    crash_sync_pullback_cap_pct: Optional[float] = None
    reorder_cooldown_sec: Optional[int] = None
    trade_start_time: Optional[str] = None
    trade_end_time: Optional[str] = None
    scan_interval_sec: Optional[int] = None
    liquidate_before_close: Optional[bool] = None
    liquidate_time: Optional[str] = None
    overnight_keep_slots: Optional[int] = None
    overnight_max_per_strategy: Optional[int] = None
    order_method: Optional[str] = None

# 자동매매 설정에서 프론트와 주고받는 전체 필드 목록
AUTO_TRADE_FIELDS = [
    "is_enabled", "max_invest_amount", "stop_loss_rate", "take_profit_rate",
    "watchlist_codes", "screener_condition_names", "screener_verify_condition_names",
    "use_sangtta", "sangtta_condition_names", "sangtta_verify_condition_names",
    "use_breakout", "breakout_condition_names", "breakout_verify_condition_names",
    "use_jongga",
    "include_leverage", "include_inverse", "include_double_inverse",
    "buy_below_price", "min_change_rate_buy",
    "trailing_stop_pct", "atr_mult_stop", "atr_mult_trail", "atr_period",
    "profit_lock_trigger", "profit_lock_floor",
    "use_entry_gate", "require_above_open", "require_above_vwap",
    "day_position_min", "day_position_max", "volume_ratio_min",
    "legacy_rsi_min", "legacy_rsi_max", "legacy_max_slots", "use_legacy",
    "legacy_ema_exit_enabled", "legacy_ema_exit_period", "legacy_ema_exit_soft_min",
    "legacy_ema_exit_band_pct",
    "sizing_method", "buy_amount_unit",
    "initial_min_amount", "initial_max_amount",
    "initial_min_deposit_pct", "initial_max_deposit_pct",
    "signal_min_threshold", "signal_max_threshold",
    "add_buy_amount", "add_buy_deposit_pct", "add_buy_trigger", "manual_avg_down_pct",
    "max_concurrent_positions", "cash_reserve_pct", "max_daily_buys", "daily_loss_limit", "daily_profit_target",
    "market_risk_enabled", "market_risk_index", "market_risk_change_pct",
    "market_risk_max_buys_per_strategy",
    "market_risk_block_legacy", "market_risk_block_sangtta", "market_risk_block_breakout",
    "market_risk_block_jongga", "market_risk_block_fractal", "market_risk_block_ma1592",
    "market_surge_enabled", "market_surge_index", "market_surge_change_pct",
    "market_surge_max_buys_per_strategy",
    "market_surge_block_legacy", "market_surge_block_sangtta", "market_surge_block_breakout",
    "market_surge_block_jongga", "market_surge_block_fractal", "market_surge_block_ma1592",
    "crash_sync_block_enabled", "crash_sync_index_pct", "crash_sync_error_pct",
    "crash_sync_pullback_cap_pct",
    "reorder_cooldown_sec", "trade_start_time", "trade_end_time", "scan_interval_sec",
    "liquidate_before_close", "liquidate_time", "overnight_keep_slots", "overnight_max_per_strategy", "order_method",
    # 상따 전용 설정
    "sangtta_max_slots", "sangtta_buy_amount", "sangtta_buy_deposit_pct",
    "sangtta_trade_start_time", "sangtta_trade_end_time",
    "sangtta_change_min", "sangtta_change_max",
    "limit_break_soft_pct", "limit_break_hard_pct",
    "sharp_drop_soft_pct", "sharp_drop_hard_pct", "soft_confirm_polls",
    # 과매도 돌파 전용 설정
    "breakout_max_slots", "breakout_buy_amount", "breakout_buy_deposit_pct",
    "breakout_trade_start_time", "breakout_trade_end_time",
    "breakout_level_mode", "breakout_n_day", "breakout_vol_mult",
    "breakout_body_pct", "breakout_range_mult", "breakout_require_ma20_cross",
    "breakout_ma20_mode", "breakout_ma20_grace_bars",
    "breakout_max_change_pct", "breakout_stop_loss_pct",
    "breakout_trailing_start_pct", "breakout_trailing_pct",
    "struct_break_soft_pct", "struct_break_hard_pct",
    "breakout_entry_hard", "breakout_entry_soft", "breakout_entry_soft_polls",
    "breakout_entry_hold", "breakout_hold_expire_bars",
    "breakout_hold_rsi_min", "breakout_rsi_period",
    "breakout_require_program_net", "breakout_program_lookback",
    "breakout_program_min_buy",
    # 종가배팅 전용 설정
    "use_jongga", "jongga_max_slots", "jongga_buy_amount", "jongga_buy_deposit_pct",
    "jongga_trade_start_time", "jongga_pick_end_time", "jongga_trade_end_time",
    "jongga_rank_limit", "jongga_stop_loss_pct",
    "jongga_trailing_start_pct", "jongga_trailing_pct",
    "jongga_w_pullback", "jongga_w_amount", "jongga_w_change",
    "jongga_pig_split", "jongga_leg1_pct", "jongga_leg2_pct", "jongga_leg3_pct",
    "jongga_leg2_start_time", "jongga_leg3_start_time", "jongga_leg3_end_time",
    "jongga_avg_down_pct", "jongga_pig_bid_ask_ratio", "jongga_pig_levels",
    "use_fractal", "fractal_condition_names", "fractal_verify_condition_names",
    "fractal_max_slots", "fractal_watch_slots",
    "fractal_trade_start_time", "fractal_trade_end_time",
    "fractal_risk_pct", "fractal_qty_cap", "fractal_rr",
    "fractal_stop_ema", "fractal_stop_tick_buffer",
    "fractal_watching_timeout_min",
    "fractal_liquidate_before_close", "fractal_liquidate_time",
    "fractal_invalidation_100ema",
    "use_ma1592", "ma1592_condition_names", "ma1592_max_slots", "ma1592_l1_limit", "ma1592_ma_source",
    "ma1592_require_ma_slope_up", "ma1592_min_trading_value", "ma1592_hold_bars",
    "ma1592_break_before_entry_pct", "ma1592_touch_buffer_pct",
    "ma1592_require_bullish_candle", "ma1592_prev_high_lookback_days",
    "ma1592_tp1_frac", "ma1592_take_profit_pct", "ma1592_stop_pct",
    "ma1592_hard_break_pct", "ma1592_large_break_pct", "ma1592_trail_pct",
    "ma1592_impulse_min_pct",
    "ma1592_crash_pct", "ma1592_crash_bars", "ma1592_setup_expire_days",
    "ma1592_max_hold_days", "ma1592_flatten_eod", "ma1592_risk_per_trade_pct",
    "ma1592_max_invest_amount", "ma1592_trade_start_time", "ma1592_trade_end_time",
    "ma1592_hold_mode", "ma1592_exec_tf", "ma1592_entry_trigger",
    "ma1592_price_lead_near_pct", "ma1592_price_lead_far_pct", "ma1592_ledger_purge_tf",
    "ma1592_leg1_pct", "ma1592_leg2_pct", "ma1592_leg3_pct",
    "ma1592_scale_gap_pct", "ma1592_scale_hold_bars",
    "use_rwm_bowl", "rwm_condition_names", "rwm_manual_codes",
    "rwm_max_slots", "rwm_max_new_per_day", "rwm_risk_per_trade_pct",
    "rwm_max_position_pct", "rwm_max_invest_amount",
    "rwm_rsi_os_weekly", "rwm_rsi_os_daily", "rwm_rsi_pair_days", "rwm_bowl_lookback",
    "rwm_gc_fresh_days", "rwm_near_gap_pct", "rwm_ma60_slope_min_pct", "rwm_m_fresh_days",
    "rwm_pb_start", "rwm_pb_end", "rwm_max_entry_above_pct",
    "rwm_intraday_hard_buf_pct", "rwm_max_hold_days", "rwm_manual_daily_report",
    "rwm_params", "market_risk_block_rwm_bowl", "market_surge_block_rwm_bowl",
]


@router.get("/trading/settings")
async def get_trading_settings():
    """자동매매 설정 조회"""
    try:
        for db in get_db():
            session: Session = db
            settings = get_auto_trade_settings_row(session, create_default=True)

            result = {f: getattr(settings, f, None) for f in AUTO_TRADE_FIELDS}
            result["updated_at"] = settings.updated_at.isoformat() if settings.updated_at else None
            result["screener_candidate_limit"] = Config.SCREENER_CANDIDATE_LIMIT
            result["scan_target_total_limit"] = Config.SCAN_TARGET_TOTAL_LIMIT
            result["sangtta_candidate_limit"] = Config.SANGTTA_CANDIDATE_LIMIT
            result["screener_min_change_rate"] = Config.SCREENER_MIN_CHANGE_RATE
            result["screener_max_change_rate"] = Config.SCREENER_MAX_CHANGE_RATE
            result["screener_min_trade_amount_eok"] = Config.SCREENER_MIN_TRADE_AMOUNT_EOK
            return result
    except Exception as e:
        logger.error(f"자동매매 설정 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="자동매매 설정 조회 실패")

@router.get("/trading/readiness")
async def get_trading_readiness():
    """자동매매 파이프라인 준비 상태 (장외 점검용)."""
    try:
        settings = None
        for db in get_db():
            settings = get_auto_trade_settings_row(db)
            break

        mock = Config.KIWOOM_USE_MOCK_ACCOUNT
        acct = Config.KIWOOM_MOCK_ACCOUNT_NUMBER if mock else Config.KIWOOM_ACCOUNT_NUMBER
        token_ok = bool(kiwoom_api.token_manager.get_valid_token() or kiwoom_api.authenticate())

        daily_halt = check_daily_limits(settings) if settings else None
        checks = {
            "api_authenticated": token_ok,
            "account_configured": bool(acct),
            "settings_exist": settings is not None,
            "buy_conditions_set": has_buy_conditions(settings) if settings else False,
            "auto_trade_enabled": bool(settings and settings.is_enabled),
            "in_trade_hours": in_trade_hours(settings) if settings else False,
            "is_trading_day": is_krx_trading_day(),
            "trading_day_block_reason": trading_day_block_reason(),
            "allows_new_buy": allows_new_buy(settings) if settings else False,
            "new_buy_block_reason": new_buy_block_reason(settings) if settings else None,
            "daily_limit_ok": daily_halt is None,
            "scanner_running": auto_trade_scanner.is_session_active(),
            "scanner_loop_alive": auto_trade_scanner.is_running,
            "buy_executor_running": buy_order_executor.is_session_active(),
            "buy_loop_alive": buy_order_executor.is_running,
            "stop_loss_running": stop_loss_manager.is_monitoring_active(),
            "stop_loss_loop_alive": stop_loss_manager.monitoring_task_running(),
        }
        phase2 = {
            "entry_gate": bool(settings and settings.use_entry_gate),
            "pyramiding": bool(settings and (settings.sizing_method or "").upper() == "PYRAMIDING"),
            "daily_limits": bool(settings and (settings.daily_loss_limit or settings.daily_profit_target)),
            "order_method": (settings.order_method if settings else "MARKET") or "MARKET",
        }
        ready = (
            checks["api_authenticated"]
            and checks["account_configured"]
            and checks["settings_exist"]
            and checks["buy_conditions_set"]
            and checks["daily_limit_ok"]
        )
        return {
            "ready": ready,
            "checks": checks,
            "phase2": phase2,
            "today_realized_pnl": get_today_realized_pnl(),
            "daily_halt_reason": daily_halt,
            "mock_mode": mock,
            "timestamp": kst_now_iso(),
        }
    except Exception as e:
        logger.error(f"자동매매 readiness 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="readiness 조회 실패")

@router.get("/trading/activity-log")
async def get_trading_activity_log(limit: int = 80):
    """자동매매 실시간 활동 로그 + 실행 상태."""
    try:
        settings = None
        for db in get_db():
            settings = get_auto_trade_settings_row(db)
            break

        scan = auto_trade_scanner.get_status()
        daily_halt = check_daily_limits(settings) if settings else None
        session_window = (
            linked_trading_session_window_str(settings) if settings else None
        )
        from utils.api_traffic_guard import get_traffic_status
        scan_load = scan.get("scan_load") or auto_trade_scanner.get_scan_load()
        runtime = {
            "auto_trade_enabled": bool(settings and settings.is_enabled),
            "in_trade_hours": in_trade_hours(settings) if settings else False,
            "in_linked_session": in_linked_trading_session(settings) if settings else False,
            "linked_session_window": session_window,
            "stop_loss_session_window": stop_loss_monitoring_window_str(),
            "in_stop_loss_session": is_stop_loss_monitoring_session(settings),
            "trade_start_time": settings.trade_start_time if settings else None,
            "trade_end_time": settings.trade_end_time if settings else None,
            "is_trading_day": is_krx_trading_day(),
            "trading_day_block_reason": trading_day_block_reason(),
            "allows_new_buy": allows_new_buy(settings) if settings else False,
            "new_buy_block_reason": new_buy_block_reason(settings) if settings else None,
            "scanner_running": auto_trade_scanner.is_session_active(),
            "scanner_loop_alive": auto_trade_scanner.is_running,
            "buy_executor_running": buy_order_executor.is_session_active(),
            "buy_loop_alive": buy_order_executor.is_running,
            "stop_loss_running": stop_loss_manager.is_monitoring_active(),
            "stop_loss_loop_alive": stop_loss_manager.monitoring_task_running(),
            "last_sync_at": (
                stop_loss_manager._last_cycle_at.isoformat()
                if getattr(stop_loss_manager, "_last_cycle_at", None)
                else None
            ),
            "monitor_interval_sec": stop_loss_manager.monitoring_interval,
            "last_scan_at": scan.get("last_scan_at"),
            "last_scan_targets": scan.get("last_scan_targets", 0),
            "last_scan_created": scan.get("last_scan_created", 0),
            "last_scan_by_strategy": scan.get("last_scan_by_strategy") or {},
            "last_scan_duration_sec": scan_load.get("last_scan_duration_sec"),
            "scan_interval_sec": scan.get("scan_interval_sec", 120),
            "scan_load": scan_load,
            "daily_halt_reason": daily_halt,
            "today_realized_pnl": get_today_realized_pnl(),
            "mock_mode": Config.KIWOOM_USE_MOCK_ACCOUNT,
        }
        traffic = get_traffic_status()
        return {
            "runtime": runtime,
            "events": merge_activity_events(
                activity_log.get_recent(min(max(limit, 1), 200)),
                min(max(limit, 1), 200),
            ),
            "api_rate_limit": api_rate_limiter.get_status_info(),
            "api_traffic": traffic,
            "timestamp": kst_now_iso(),
        }
    except Exception as e:
        logger.error(f"활동 로그 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="활동 로그 조회 실패")

@router.post("/trading/settings")
async def save_trading_settings(req: TradingSettingsRequest):
    """자동매매 설정 저장"""
    # Debug: log incoming payload and which fields were provided by client
    try:
        logger.info(f"[SETTINGS] save_trading_settings called; provided_fields={getattr(req, 'model_fields_set', None)}")
        try:
            # Pydantic v2: model_dump returns dict of all fields (including None)
            logger.debug(f"[SETTINGS] payload dump: {req.model_dump()}")
        except Exception:
            logger.debug("[SETTINGS] payload dump unavailable")
    except Exception:
        # non-fatal logging failure; continue
        pass
    try:
        resumed_daily_halt = False
        enabled_after_save = bool(getattr(req, "is_enabled", False))
        result: dict = {}
        for db in get_db():
            session: Session = db
            settings = get_auto_trade_settings_row(session)
            if not settings:
                settings = AutoTradeSettings(account_mode=get_account_mode())
                session.add(settings)

            # 전달된 값만 반영 (None은 기존값 유지, 수익잠금은 요청에 포함된 null로 비활성화)
            fields_set = getattr(req, "model_fields_set", None) or set()
            old_loss_limit = settings.daily_loss_limit
            old_profit_target = settings.daily_profit_target
            text_fields = {
                "watchlist_codes", "screener_condition_names", "screener_verify_condition_names",
                "sangtta_condition_names", "sangtta_verify_condition_names",
                "breakout_condition_names", "breakout_verify_condition_names",
                "fractal_condition_names", "fractal_verify_condition_names",
                "ma1592_condition_names",
                "rwm_condition_names", "rwm_manual_codes", "rwm_params",
            }
            bool_fields = {"is_enabled", "liquidate_before_close", "use_entry_gate",
                           "require_above_open", "require_above_vwap",
                           "include_leverage", "include_inverse", "include_double_inverse",
                           "use_breakout", "use_jongga", "use_fractal", "use_ma1592", "jongga_pig_split",
                           "use_legacy", "use_sangtta",
                           "breakout_entry_hard", "breakout_entry_soft", "breakout_entry_hold",
                           "breakout_require_ma20_cross", "breakout_require_program_net",
                           "legacy_ema_exit_enabled",
                           "market_risk_enabled",
                           "market_risk_block_legacy", "market_risk_block_sangtta",
                           "market_risk_block_breakout", "market_risk_block_jongga",
                           "market_risk_block_fractal", "market_risk_block_ma1592",
                           "market_surge_enabled",
                           "market_surge_block_legacy", "market_surge_block_sangtta",
                           "market_surge_block_breakout",
                           "market_surge_block_jongga", "market_surge_block_fractal",
                           "market_surge_block_ma1592",
                           "crash_sync_block_enabled",
                           "fractal_liquidate_before_close", "fractal_invalidation_100ema",
                           "ma1592_require_ma_slope_up", "ma1592_require_bullish_candle",
                           "ma1592_flatten_eod",
                           "use_rwm_bowl", "rwm_manual_daily_report",
                           "market_risk_block_rwm_bowl", "market_surge_block_rwm_bowl"}
            for f in AUTO_TRADE_FIELDS:
                if not hasattr(req, f):
                    continue
                val = getattr(req, f)
                if f in text_fields and f in fields_set:
                    setattr(settings, f, val if val else None)
                elif f in bool_fields and f in fields_set:
                    setattr(settings, f, bool(val))
                elif val is not None:
                    setattr(settings, f, val)
                elif f in (
                    "profit_lock_trigger", "profit_lock_floor",
                    "legacy_rsi_min", "legacy_rsi_max",
                ) and f in fields_set:
                    setattr(settings, f, None)
            if "rwm_manual_codes" in fields_set:
                from utils.rwm_bowl import DEFAULT_PARAMS as _RWM_P, parse_code_list
                _codes = parse_code_list(settings.rwm_manual_codes)
                _cap = int(_RWM_P.get("max_manual_codes") or 50)
                if len(_codes) > _cap:
                    raise HTTPException(
                        status_code=400,
                        detail=f"RWM 수동 종목은 최대 {_cap}개입니다 (입력 {len(_codes)}개)",
                    )
                settings.rwm_manual_codes = ",".join(_codes) or None
            if "rwm_params" in fields_set and settings.rwm_params:
                import json as _json_mod
                try:
                    _adv = _json_mod.loads(settings.rwm_params)
                    if not isinstance(_adv, dict):
                        raise ValueError("object required")
                except ValueError:
                    raise HTTPException(status_code=400, detail="RWM 고급 파라미터는 JSON 객체여야 합니다")
            if settings.breakout_level_mode not in (
                "prev_high", "n_day_high", "prev_bar_high", "n_bar_high",
            ):
                settings.breakout_level_mode = "prev_high"
            if str(getattr(settings, "market_risk_index", "") or "").lower() not in (
                "kospi", "kosdaq", "either", "both", "per_market",
            ):
                settings.market_risk_index = "kospi"
            if str(getattr(settings, "market_surge_index", "") or "").lower() not in (
                "kospi", "kosdaq", "either", "both", "per_market",
            ):
                settings.market_surge_index = "either"
            if getattr(settings, "market_risk_max_buys_per_strategy", None) is None:
                settings.market_risk_max_buys_per_strategy = 2
            try:
                settings.market_risk_max_buys_per_strategy = max(
                    0, int(settings.market_risk_max_buys_per_strategy)
                )
            except (TypeError, ValueError):
                settings.market_risk_max_buys_per_strategy = 2
            if getattr(settings, "market_surge_max_buys_per_strategy", None) is None:
                settings.market_surge_max_buys_per_strategy = 0
            try:
                settings.market_surge_max_buys_per_strategy = max(
                    0, int(settings.market_surge_max_buys_per_strategy)
                )
            except (TypeError, ValueError):
                settings.market_surge_max_buys_per_strategy = 0
            try:
                settings.overnight_keep_slots = max(
                    0, min(20, int(getattr(settings, "overnight_keep_slots", None) or 3)),
                )
            except (TypeError, ValueError):
                settings.overnight_keep_slots = 3
            try:
                settings.overnight_max_per_strategy = max(
                    1, min(5, int(getattr(settings, "overnight_max_per_strategy", None) or 1)),
                )
            except (TypeError, ValueError):
                settings.overnight_max_per_strategy = 1
            if getattr(settings, "legacy_ema_exit_enabled", None) is None:
                settings.legacy_ema_exit_enabled = True
            try:
                settings.legacy_ema_exit_period = max(
                    5, min(300, int(getattr(settings, "legacy_ema_exit_period", None) or 90)),
                )
            except (TypeError, ValueError):
                settings.legacy_ema_exit_period = 90
            try:
                settings.legacy_ema_exit_soft_min = max(
                    1, min(60, int(getattr(settings, "legacy_ema_exit_soft_min", None) or 10)),
                )
            except (TypeError, ValueError):
                settings.legacy_ema_exit_soft_min = 10
            try:
                settings.legacy_ema_exit_band_pct = max(
                    0.0, min(10.0, float(
                        getattr(settings, "legacy_ema_exit_band_pct", None)
                        if getattr(settings, "legacy_ema_exit_band_pct", None) is not None
                        else 1.0
                    )),
                )
            except (TypeError, ValueError):
                settings.legacy_ema_exit_band_pct = 1.0
            if float(settings.struct_break_hard_pct or 0) < float(settings.struct_break_soft_pct or 0):
                settings.struct_break_hard_pct = settings.struct_break_soft_pct
            lo = float(settings.sangtta_change_min if settings.sangtta_change_min is not None else 12.0)
            hi = float(settings.sangtta_change_max if settings.sangtta_change_max is not None else 15.0)
            if hi < lo:
                lo, hi = hi, lo
            settings.sangtta_change_min = lo
            settings.sangtta_change_max = hi
            if (settings.sizing_method or "").upper() == "PYRAMIDING":
                from utils.auto_trade_engine import normalize_pyramid_amounts
                strong_amt, weak_amt = normalize_pyramid_amounts(
                    settings.initial_min_amount, settings.initial_max_amount,
                )
                settings.initial_min_amount = strong_amt
                settings.initial_max_amount = weak_amt
            settings.updated_at = datetime.utcnow()

            # 일일 손실/이익 한도를 완화해 당일 손익이 다시 허용되면 자동 재개
            # (한도 도달로 OFF된 뒤 한도만 올린 경우·잔존 OFF — 순수 수동 OFF는 제외)
            if should_resume_after_daily_limit_change(
                old_loss_limit=old_loss_limit,
                old_profit_target=old_profit_target,
                new_loss_limit=settings.daily_loss_limit,
                new_profit_target=settings.daily_profit_target,
                pnl=get_today_realized_pnl(),
                currently_enabled=bool(settings.is_enabled),
            ):
                settings.is_enabled = True
                resumed_daily_halt = True
                from utils.auto_trade_engine import clear_daily_limit_halt
                clear_daily_limit_halt()
                logger.info(
                    "[SETTINGS] 일일 한도 완화/잔존 OFF 해제 → 자동매매 자동 재개 "
                    f"(손실한도 {old_loss_limit}→{settings.daily_loss_limit}, "
                    f"이익목표 {old_profit_target}→{settings.daily_profit_target})"
                )

            from managers.stop_loss_manager import stop_loss_manager
            from managers.buy_order_executor import buy_order_executor
            synced = stop_loss_manager.propagate_exit_settings_to_holdings(session)
            session.commit()
            stop_loss_manager.invalidate_settings_cache()
            buy_order_executor.invalidate_settings_cache()

            result = {f: getattr(settings, f, None) for f in AUTO_TRADE_FIELDS}
            if synced:
                result["positions_exit_synced"] = synced
            if resumed_daily_halt:
                result["resumed_from_daily_halt"] = True

            enabled_after_save = bool(settings.is_enabled)

        # UI의 자동매매 ON/OFF를 실제 실행기 상태에 반영 (세션 종료 후 호출)
        try:
            await apply_auto_trade_state(enabled_after_save)
            if resumed_daily_halt:
                log_activity(
                    "SYSTEM",
                    "일일 한도 완화로 자동매매 재개 — 스캐너·매수 재기동",
                    "info",
                )
        except Exception as e:
            logger.error(f"자동매매 상태 적용 실패: {e}")

        result["message"] = (
            "일일 한도 완화로 자동매매를 다시 시작했습니다."
            if resumed_daily_halt
            else "자동매매 설정이 저장되었습니다."
        )
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"자동매매 설정 저장 오류: {e}")
        raise HTTPException(status_code=500, detail="자동매매 설정 저장 실패")


class KrxHolidayRequest(BaseModel):
    holiday_date: str  # YYYY-MM-DD
    name: str
    is_closed: Optional[bool] = True


@router.get("/trading/holidays")
async def get_trading_holidays(year: Optional[int] = None):
    """KRX 휴장일 목록 (DB). year 생략 시 전체."""
    try:
        from utils.krx_holiday_store import list_holidays
        y = year if year is not None else kst_today().year
        rows = list_holidays(y)
        return {"year": y, "holidays": rows, "count": len(rows)}
    except Exception as e:
        logger.error(f"휴장일 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="휴장일 조회 실패")


@router.post("/trading/holidays")
async def add_trading_holiday(req: KrxHolidayRequest):
    """휴장일 추가·같은 날짜면 이름 갱신."""
    try:
        from utils.krx_holiday_store import add_holiday
        d = datetime.strptime(req.holiday_date.strip()[:10], "%Y-%m-%d").date()
        row = add_holiday(d, req.name.strip() or "휴장", is_closed=req.is_closed is not False)
        return {"message": "휴장일이 저장되었습니다.", "holiday": row}
    except ValueError:
        raise HTTPException(status_code=400, detail="날짜 형식은 YYYY-MM-DD")
    except Exception as e:
        logger.error(f"휴장일 저장 오류: {e}")
        raise HTTPException(status_code=500, detail="휴장일 저장 실패")


@router.delete("/trading/holidays/{holiday_id}")
async def remove_trading_holiday(holiday_id: int):
    try:
        from utils.krx_holiday_store import delete_holiday
        if not delete_holiday(holiday_id):
            raise HTTPException(status_code=404, detail="휴장일을 찾을 수 없습니다")
        return {"message": "휴장일이 삭제되었습니다."}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"휴장일 삭제 오류: {e}")
        raise HTTPException(status_code=500, detail="휴장일 삭제 실패")


# 매수 주문 관련 API
class BuyOrderRequest(BaseModel):
    stock_code: str
    quantity: int
    price: int = 0  # 0이면 시장가
    order_type: str = "3"  # "3": 시장가, "0": 지정가(보통)  (키움 kt10000 기준)

@router.post("/trading/buy")
async def place_buy_order(req: BuyOrderRequest):
    """주식 매수 주문"""
    try:
        logger.info(f"매수 주문 요청: {req.stock_code}, 수량: {req.quantity}, 가격: {req.price}")

        # UI에서 들어오는 코드(01/00) 호환: 01(시장가)->3, 00(지정가)->0
        mapped_order_type = req.order_type
        if mapped_order_type in ("01", "market", "MARKET"):
            mapped_order_type = "3"
        elif mapped_order_type in ("00", "limit", "LIMIT"):
            mapped_order_type = "0"

        from utils.market_hours import is_krx_session
        stex = "KRX"
        price = int(req.price or 0)
        if not is_krx_session():
            stex = "SOR"
            if mapped_order_type == "3":
                mapped_order_type = "0"
            if price <= 0:
                live_px = await kiwoom_api.get_current_price(
                    req.stock_code, allow_off_hours=True,
                )
                if not live_px:
                    return {
                        "success": False,
                        "message": "NXT/연장 매수: 현재가를 조회할 수 없습니다",
                        "stock_code": req.stock_code,
                    }
                price = int(live_px)

        result = await kiwoom_api.place_buy_order(
            stock_code=req.stock_code,
            quantity=req.quantity,
            price=price,
            order_type=mapped_order_type,
            dmst_stex_tp=stex,
        )
        
        if result.get("success"):
            logger.info(f"매수 주문 성공: {req.stock_code}")
            return {
                "success": True,
                "message": "매수 주문이 성공적으로 접수되었습니다.",
                "order_id": result.get("order_id", ""),
                "stock_code": req.stock_code,
                "quantity": req.quantity,
                "price": req.price
            }
        else:
            logger.error(f"매수 주문 실패: {req.stock_code} - {result.get('error')}")
            return {
                "success": False,
                "message": f"매수 주문 실패: {result.get('error')}",
                "stock_code": req.stock_code
            }
            
    except Exception as e:
        logger.error(f"매수 주문 API 오류: {e}")
        raise HTTPException(status_code=500, detail="매수 주문 중 오류가 발생했습니다.")

@router.get("/trading/orders")
async def get_order_history(limit: int = 100):
    """매수 주문·체결 내역 (ORDERED·FILLED·FAILED).

    같은 시그널에 여러 체결(1·2·3차 등)이 있으면 체결 건별로 분리해 반환한다.
    """
    try:
        orders = []
        for db in get_db():
            session: Session = db
            cap = min(max(limit, 1), 200)
            rows = (
                session.query(PendingBuySignal)
                .filter(
                    PendingBuySignal.status.in_(["ORDERED", "FAILED", "FILLED", "COMPLETED"])
                )
                .order_by(PendingBuySignal.detected_at.desc())
                .limit(cap)
                .all()
            )
            signal_ids = [r.id for r in rows]
            fills_by_signal: Dict[int, List[PositionBuyFill]] = {}
            if signal_ids:
                for fill in (
                    session.query(PositionBuyFill)
                    .filter(PositionBuyFill.signal_id.in_(signal_ids))
                    .order_by(PositionBuyFill.filled_at.asc())
                    .all()
                ):
                    fills_by_signal.setdefault(fill.signal_id, []).append(fill)

            from utils.auto_trade_engine import parse_signal_meta
            from utils.stock_exit_replay import STRATEGY_LABELS, _normalize_strategy

            def _strategy_fields(meta: Dict) -> tuple:
                raw_strategy = meta.get("strategy") or meta.get("strategy_key")
                strategy_key = _normalize_strategy(raw_strategy) if raw_strategy else None
                if not raw_strategy and meta.get("gate_pack"):
                    strategy_key = _normalize_strategy(str(meta.get("gate_pack")))
                return strategy_key, (
                    STRATEGY_LABELS.get(strategy_key) if strategy_key else None
                )

            def _entry_leg_from(meta: Dict, fill: Optional[PositionBuyFill] = None) -> Optional[int]:
                note = (fill.note if fill else None) or ""
                for token in ("종가배팅", "역매공파", "15/92홀드", "MA1592"):
                    if token in note:
                        try:
                            # "종가배팅 2차" / "15/90홀드 3차"
                            part = note.split(token, 1)[1].strip()
                            return int("".join(ch for ch in part if ch.isdigit()) or 0) or None
                        except (TypeError, ValueError):
                            pass
                for key in ("entry_leg", "jongga_entry_leg", "ymgp_entry_leg", "ma1592_entry_leg"):
                    try:
                        v = int(meta.get(key) or 0)
                        if v > 0:
                            return v
                    except (TypeError, ValueError):
                        continue
                if fill and str(fill.fill_type or "").upper() == "ADD":
                    return 2
                if fill and str(fill.fill_type or "").upper() == "INITIAL":
                    return 1
                return None

            for row in rows:
                fill_rows = fills_by_signal.get(row.id) or []
                meta = parse_signal_meta(row)
                strategy_key, strategy_label = _strategy_fields(meta)

                # 체결 이력이 있으면 건별로 분리 (1·2·3차 등)
                if fill_rows and row.status in ("FILLED", "COMPLETED"):
                    for idx, fill in enumerate(fill_rows, start=1):
                        entry_leg = _entry_leg_from(meta, fill) or idx
                        fill_type = str(fill.fill_type or "").upper() or None
                        # 체결 시 저장된 note가 있으면 유지 (추가매수로 신호 meta가 덮여도 차수 보존)
                        fill_note = fill.note
                        if not fill_note:
                            if strategy_key == "jongga":
                                fill_note = f"종가배팅 {entry_leg}차"
                            elif strategy_key == "ymgp":
                                fill_note = f"역매공파 {entry_leg}차"
                            elif strategy_key == "ma1592":
                                fill_note = f"15/92홀드 {entry_leg}차"
                        orders.append(
                            {
                                "id": f"{row.id}-{fill.id}",
                                "signal_id": row.id,
                                "fill_id": fill.id,
                                "stock_code": row.stock_code,
                                "stock_name": row.stock_name,
                                "status": row.status,
                                "detected_at": utc_naive_to_api_iso(row.detected_at),
                                "filled_at": utc_naive_to_api_iso(fill.filled_at),
                                "fill_price": int(fill.price) if fill.price is not None else None,
                                "fill_quantity": int(fill.quantity) if fill.quantity is not None else None,
                                "fill_amount": int(fill.amount) if fill.amount is not None else None,
                                "fill_type": fill_type,
                                "fill_note": fill_note,
                                "entry_leg": entry_leg,
                                "condition_id": row.condition_id,
                                "failure_reason": getattr(row, "failure_reason", None),
                                "strategy_key": strategy_key,
                                "strategy_label": strategy_label,
                            }
                        )
                    continue

                initial = next(
                    (f for f in fill_rows if f.fill_type == "INITIAL"),
                    fill_rows[0] if fill_rows else None,
                )
                fill_qty = sum(int(f.quantity or 0) for f in fill_rows) if fill_rows else None
                fill_amt = sum(int(f.amount or 0) for f in fill_rows) if fill_rows else None
                orders.append(
                    {
                        "id": row.id,
                        "signal_id": row.id,
                        "stock_code": row.stock_code,
                        "stock_name": row.stock_name,
                        "status": row.status,
                        "detected_at": utc_naive_to_api_iso(row.detected_at),
                        "filled_at": utc_naive_to_api_iso(initial.filled_at) if initial else None,
                        "fill_price": int(initial.price) if initial else None,
                        "fill_quantity": fill_qty,
                        "fill_amount": fill_amt,
                        "fill_type": (initial.fill_type if initial else None),
                        "fill_note": (initial.note if initial else None),
                        "entry_leg": _entry_leg_from(meta, initial),
                        "condition_id": row.condition_id,
                        "failure_reason": getattr(row, "failure_reason", None),
                        "strategy_key": strategy_key,
                        "strategy_label": strategy_label,
                    }
                )

            # 최신 체결 시각 기준으로 정렬·상한
            def _sort_key(o: Dict) -> str:
                return str(o.get("filled_at") or o.get("detected_at") or "")

            orders.sort(key=_sort_key, reverse=True)
            orders = orders[:cap]
            break

        return {
            "orders": orders,
            "total": len(orders)
        }
        
    except Exception as e:
        logger.error(f"주문 내역 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="주문 내역 조회 중 오류가 발생했습니다.")
