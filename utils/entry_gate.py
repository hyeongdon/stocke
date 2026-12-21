"""전략별 진입 게이트 (비동기) — 차트·수급 컨텍스트를 받아 매수 가능 여부를 판정."""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from core.config import Config
from core.models import AutoTradeSettings
from api.api_rate_limiter import api_rate_limiter
from utils.datetime_kst import as_kst, kst_date_str, now_kst
from utils.program_net_continuation import (
    DEFAULT_LOOKBACK as PROGRAM_LOOKBACK_DEFAULT,
    DEFAULT_MIN_BUY as PROGRAM_MIN_BUY_DEFAULT,
    program_net_continuation_ok,
)
from utils.auto_trade_sizing import effective_ma1592_max_slots
from utils.strategy_slots import (
    _count_strategy_slots,
    allows_strategy_new_buy,
    is_strategy_slot_available,
)
from utils.breakout_signals import (
    BREAKOUT_BAR_INTERVAL,
    _breakout_entry_flags,
    _breakout_pullback_cap,
    _session_high_from_minute_bars,
    compute_legacy_rsi14,
    estimate_upper_limit_price,
    evaluate_oversold_breakout_from_ctx,
    evaluate_sangtta_breakout_from_ctx,
    get_breakout_entry_soft_streak,
    resolve_breakout_hold_from_minute_bars,
    resolve_breakout_level_from_minute_bars,
    resolve_breakout_ma20_grace_from_minute_bars,
    update_breakout_entry_soft_streak,
)

logger = logging.getLogger(__name__)

# 진입 게이트·체결 체크리스트 VWAP 계산에 동일 봉 주기 사용
VWAP_BAR_INTERVAL = "5M"


async def _load_daily_gate_bars(kiwoom_api, stock_code: str) -> Tuple[Optional[Dict], Optional[Dict], str]:
    """(today_bar, prev_bar, fail_reason)."""
    code = getattr(kiwoom_api, "normalize_stock_code", lambda c: c)(stock_code)
    daily_bars = await kiwoom_api.get_stock_chart_data(code, "1D")
    if not daily_bars:
        if not api_rate_limiter.is_api_available():
            return None, None, "API 호출 제한(일봉)"
        return None, None, "일봉 데이터 없음(게이트)"

    today_str = kst_date_str()
    today_bar = None
    prev_bar = None
    for bar in reversed(daily_bars):
        ts = str(bar.get("timestamp", ""))[:10]
        if ts == today_str:
            today_bar = bar
            break
    if not today_bar:
        today_bar = daily_bars[-1]
    for bar in reversed(daily_bars):
        ts = str(bar.get("timestamp", ""))[:10]
        if ts != str(today_bar.get("timestamp", ""))[:10]:
            prev_bar = bar
            break
    return today_bar, prev_bar, ""


async def _eval_legacy_momentum(
    kiwoom_api,
    settings: AutoTradeSettings,
    stock_code: str,
    current_price: int,
    *,
    skip_volume_ratio: bool = False,
    skip_day_position: bool = False,
) -> Tuple[bool, str]:
    """기존 진입 게이트 AND 묶음 (legacy_momentum)."""
    if not settings.use_entry_gate:
        return True, "게이트 비활성"

    if not current_price or current_price <= 0:
        return False, "현재가 없음"

    code = getattr(kiwoom_api, "normalize_stock_code", lambda c: c)(stock_code)
    daily_bars = await kiwoom_api.get_stock_chart_data(code, "1D")
    if not daily_bars:
        if not api_rate_limiter.is_api_available():
            return False, "API 호출 제한(일봉)"
        return False, "일봉 데이터 없음(게이트)"

    today_str = kst_date_str()
    today_bar = None
    prev_bar = None
    for bar in reversed(daily_bars):
        ts = str(bar.get("timestamp", ""))[:10]
        if ts == today_str:
            today_bar = bar
            break
    if not today_bar:
        today_bar = daily_bars[-1]
    for bar in reversed(daily_bars):
        ts = str(bar.get("timestamp", ""))[:10]
        if ts != str(today_bar.get("timestamp", ""))[:10]:
            prev_bar = bar
            break

    day_open = int(today_bar.get("open") or 0)
    day_high = int(today_bar.get("high") or current_price)
    day_low = int(today_bar.get("low") or current_price)
    day_volume = int(today_bar.get("volume") or 0)
    prev_volume = int(prev_bar.get("volume") or 0) if prev_bar else 0
    prev_close = int(prev_bar.get("close") or 0) if prev_bar else 0

    if settings.use_entry_gate:
        if settings.require_above_open and day_open > 0 and current_price < day_open:
            return False, f"시가 미만 ({current_price:,} < {day_open:,})"

        if settings.require_above_vwap:
            minute_bars = await kiwoom_api.get_stock_chart_data(code, VWAP_BAR_INTERVAL)
            vwap = _compute_vwap(minute_bars, today_str)
            if vwap is None:
                if not api_rate_limiter.is_api_available():
                    return False, "API 호출 제한(VWAP)"
                return False, "VWAP 계산 불가"
            if current_price < vwap:
                return False, f"VWAP 미만 ({current_price:,} < {vwap:,.0f})"

        pos_min = None if skip_day_position else settings.day_position_min
        if pos_min is not None and day_high > day_low:
            position = (current_price - day_low) / (day_high - day_low)
            if position < float(pos_min):
                return False, f"당일 위치 부족 ({position:.2f} < {pos_min})"

        pos_max = None if skip_day_position else getattr(settings, "day_position_max", None)
        if pos_max is not None and day_high > day_low:
            position = (current_price - day_low) / (day_high - day_low)
            if position > float(pos_max):
                return False, f"당일 위치 과열 ({position:.2f} > {pos_max})"

        vol_ratio_min = None if skip_volume_ratio else settings.volume_ratio_min
        if vol_ratio_min is not None and prev_volume > 0:
            ratio = day_volume / prev_volume * 100
            if ratio < float(vol_ratio_min):
                return False, f"거래량비 부족 ({ratio:.0f}% < {vol_ratio_min}%)"

        rsi_min = getattr(settings, "legacy_rsi_min", None)
        rsi_max = getattr(settings, "legacy_rsi_max", None)
        if rsi_min is not None or rsi_max is not None:
            rsi = compute_legacy_rsi14(daily_bars, current_price=current_price)
            if rsi is None:
                return False, "RSI(14) 계산 불가"
            if rsi_min is not None and rsi < float(rsi_min):
                return False, f"RSI 하한 미달 ({rsi:.1f} < {float(rsi_min):g})"
            if rsi_max is not None and rsi > float(rsi_max):
                return False, f"RSI 과열 ({rsi:.1f} > {float(rsi_max):g})"

    return True, "게이트 통과"


async def _eval_sangtta_breakout(
    kiwoom_api,
    settings: AutoTradeSettings,
    stock_code: str,
    current_price: int,
    change_rate: Optional[float] = None,
    *,
    ctx: Optional[Dict[str, Any]] = None,
    now: Optional[datetime] = None,
    skip_time_check: bool = False,
) -> Tuple[bool, str]:
    """상따 전용 게이트. ctx가 충분하면 API 생략."""
    merged: Dict[str, Any] = dict(ctx or {})
    need_bars = not (
        merged.get("day_open") is not None
        and (merged.get("prev_close") is not None or change_rate is not None)
    )
    if need_bars and kiwoom_api is not None:
        today_bar, prev_bar, err = await _load_daily_gate_bars(kiwoom_api, stock_code)
        if err and change_rate is None and merged.get("prev_close") is None:
            return False, err
        if today_bar:
            merged.setdefault("day_open", int(today_bar.get("open") or 0))
            merged.setdefault("day_high", int(today_bar.get("high") or current_price))
            merged.setdefault("day_low", int(today_bar.get("low") or current_price))
        if prev_bar:
            merged.setdefault("prev_close", int(prev_bar.get("close") or 0))

    if merged.get("market_cap") is None:
        try:
            from utils.fundamental_mart_store import get_latest_by_code
            fund = get_latest_by_code(
                getattr(kiwoom_api, "normalize_stock_code", lambda c: c)(stock_code)
                if kiwoom_api
                else stock_code
            ) or {}
            if fund.get("market_cap") is not None:
                merged["market_cap"] = fund.get("market_cap")
        except Exception:
            pass

    if merged.get("upper_limit_price") is None and merged.get("prev_close"):
        merged["upper_limit_price"] = estimate_upper_limit_price(int(merged["prev_close"]))

    return evaluate_sangtta_breakout_from_ctx(
        settings,
        current_price,
        change_rate,
        merged,
        now=now,
        skip_time_check=skip_time_check,
    )


async def _eval_oversold_breakout(
    kiwoom_api,
    settings: AutoTradeSettings,
    stock_code: str,
    current_price: int,
    change_rate: Optional[float] = None,
    *,
    ctx: Optional[Dict[str, Any]] = None,
    now: Optional[datetime] = None,
    skip_time_check: bool = False,
    update_soft_streak: bool = True,
) -> Tuple[bool, str]:
    """과매도 이력은 조건식(5분 RSI)에 맡기고, 소수 후보의 5분봉으로 돌파를 판정."""
    merged: Dict[str, Any] = dict(ctx or {})
    _, use_soft, soft_polls, use_hold = _breakout_entry_flags(settings)
    # 시그널 meta에는 level_price만 넣고 prev_volume을 안 넣는 경우가 많음.
    # 그때 분봉 resolve를 건너뛰면 prev_volume=0 → "비교 거래량 없음(분봉)" 오탐.
    need_level = not merged.get("level_price")
    need_volume_ctx = int(merged.get("prev_volume") or 0) <= 0
    need_hold = use_hold and "hold_structure_ok" not in merged
    # MA20 유예(N>1): 시그널 meta의 스냅샷 MA20만으로 즉시 탈락하지 않도록 5분봉 재조회
    grace_n = max(1, int(getattr(settings, "breakout_ma20_grace_bars", None) or 3))
    need_ma20_grace = bool(getattr(settings, "breakout_require_ma20_cross", False)) and grace_n > 1
    need_bars = need_level or need_volume_ctx or need_hold or need_ma20_grace
    bars = None
    if need_bars:
        code = getattr(kiwoom_api, "normalize_stock_code", lambda c: c)(stock_code)
        bars = await kiwoom_api.get_stock_chart_data(code, BREAKOUT_BAR_INTERVAL)
        if not bars:
            if not api_rate_limiter.is_api_available():
                return False, "API 호출 제한(5분봉)"
            return False, "5분봉 데이터 없음(돌파)"
        if need_level or need_volume_ctx:
            resolved, err = resolve_breakout_level_from_minute_bars(bars, settings)
            if err:
                return False, err
            merged.update(resolved or {})
        if need_ma20_grace or need_level or need_volume_ctx:
            merged.update(resolve_breakout_ma20_grace_from_minute_bars(bars, settings))
        if use_hold:
            hold_ctx = resolve_breakout_hold_from_minute_bars(
                bars,
                settings,
                stock_code,
                update_armed=update_soft_streak,
            )
            merged.update(hold_ctx)
            if hold_ctx.get("hold_armed") and update_soft_streak:
                logger.info(
                    f"📈 [돌파] 진입확인 HOLD armed {stock_code}: "
                    f"{hold_ctx.get('hold_wait_reason') or ''}"
                )

    level_price = int(merged.get("level_price") or 0)
    confirm_close = int(merged.get("confirm_close") or 0)
    confirm_high = int(merged.get("confirm_high") or 0)
    # 이미 확인봉에서 돌파했으면 틱이 레벨 근처여도 SOFT 스트릭 유지
    broken_on_confirm = bool(
        level_price
        and (confirm_close > level_price or confirm_high > level_price)
    )
    above_level = bool(
        broken_on_confirm
        or (current_price and level_price and current_price > level_price)
    )
    prev_streak = get_breakout_entry_soft_streak(stock_code)
    if update_soft_streak:
        streak = update_breakout_entry_soft_streak(stock_code, above_level)
        if use_soft and (streak != prev_streak):
            if above_level:
                logger.info(
                    f"📈 [돌파] 진입확인 SOFT {stock_code}: {streak}/{soft_polls} "
                    f"(가격={current_price:,} 레벨={level_price:,}, "
                    f"확인고가={confirm_high:,}/종가={confirm_close:,}, "
                    f"봉SOFT={int(merged.get('soft_bar_streak') or 0)})"
                )
            elif prev_streak > 0:
                logger.info(
                    f"📈 [돌파] 진입확인 SOFT 리셋 {stock_code}: {prev_streak}→0 "
                    f"(가격={current_price:,} ≤ 레벨={level_price:,})"
                )
    else:
        streak = prev_streak
    merged["entry_soft_streak"] = streak

    cap = _breakout_pullback_cap(settings)
    if cap > 0:
        if bars:
            sess_hi = _session_high_from_minute_bars(bars)
            if sess_hi:
                merged["day_high"] = max(int(merged.get("day_high") or 0), sess_hi)
        if (not merged.get("day_high") or not merged.get("prev_close")) and kiwoom_api is not None:
            today_bar, prev_bar, _err = await _load_daily_gate_bars(kiwoom_api, stock_code)
            if today_bar and not merged.get("day_high"):
                merged["day_high"] = int(today_bar.get("high") or current_price or 0)
            if prev_bar and not merged.get("prev_close"):
                merged["prev_close"] = int(prev_bar.get("close") or 0)

    if ctx is not None:
        ctx.update(merged)
    result = evaluate_oversold_breakout_from_ctx(
        settings,
        current_price,
        change_rate,
        merged,
        now=now,
        skip_time_check=skip_time_check,
    )
    if ctx is not None:
        ctx.update(merged)
    ok, reason = result
    if ok and bool(getattr(settings, "breakout_require_program_net", False)):
        lookback = max(
            1,
            int(
                getattr(settings, "breakout_program_lookback", None)
                or PROGRAM_LOOKBACK_DEFAULT
            ),
        )
        min_buy = max(
            1,
            int(
                getattr(settings, "breakout_program_min_buy", None)
                or PROGRAM_MIN_BUY_DEFAULT
            ),
        )
        series = await kiwoom_api.get_stock_program_time_series(stock_code)
        if not series.get("success"):
            if not api_rate_limiter.is_api_available():
                return False, "API 호출 제한(프로그램수급)"
            merged["program_net_checked"] = True
            merged["program_net_ok"] = False
            merged["program_net_reason"] = str(
                series.get("error") or "프로그램 시간대 데이터 없음"
            )
        else:
            clock = as_kst(now) if now else now_kst()
            prog_ok, prog_reason, prog_detail = program_net_continuation_ok(
                series.get("rows") or [],
                lookback=lookback,
                min_buy=min_buy,
                now=clock,
            )
            merged["program_net_checked"] = True
            merged.update(prog_detail)
            merged["program_net_ok"] = prog_ok
            merged["program_net_reason"] = prog_reason
        result = evaluate_oversold_breakout_from_ctx(
            settings,
            current_price,
            change_rate,
            merged,
            now=now,
            skip_time_check=skip_time_check,
        )
        if ctx is not None:
            ctx.update(merged)
        ok, reason = result
        if not ok:
            logger.info(f"📈 [돌파] 프로그램 수급 탈락 {stock_code}: {reason}")
            return result
    if ok and update_soft_streak:
        logger.info(
            f"📈 [돌파] 진입확인 통과 {stock_code}: {reason}"
        )
    return result


async def evaluate_gate_pack(
    kiwoom_api,
    settings: AutoTradeSettings,
    pack_name: str,
    stock_code: str,
    current_price: int,
    *,
    change_rate: Optional[float] = None,
    ctx: Optional[Dict[str, Any]] = None,
    now: Optional[datetime] = None,
    skip_time_check: bool = False,
    update_soft_streak: bool = True,
) -> Tuple[bool, str]:
    """게이트 패키지 평가. pack: legacy_momentum | sangtta_breakout | oversold_breakout."""
    pack = (pack_name or "legacy_momentum").strip().lower()
    if pack in ("sangtta", "sangtta_breakout"):
        return await _eval_sangtta_breakout(
            kiwoom_api,
            settings,
            stock_code,
            current_price,
            change_rate,
            ctx=ctx,
            now=now,
            skip_time_check=skip_time_check,
        )
    if pack in ("breakout", "oversold_breakout"):
        return await _eval_oversold_breakout(
            kiwoom_api,
            settings,
            stock_code,
            current_price,
            change_rate,
            ctx=ctx,
            now=now,
            skip_time_check=skip_time_check,
            update_soft_streak=update_soft_streak,
        )
    if pack in ("ymgp", "yeokmaegongpa"):
        return False, "역매공파 전략 폐기"
    if pack in ("jongga", "jongga_closing", "closing_bet"):
        return await _eval_jongga(
            kiwoom_api,
            settings,
            stock_code,
            current_price,
            change_rate,
            ctx=ctx,
            now=now,
            skip_time_check=skip_time_check,
        )
    if pack in ("fractal", "ema_fractal_pullback"):
        return await _eval_ema_fractal_pullback(
            kiwoom_api,
            settings,
            stock_code,
            current_price,
            change_rate,
            ctx=ctx,
            now=now,
            skip_time_check=skip_time_check,
        )
    if pack in ("ma1592", "ma1592_hold", "ma1590", "ma1590_hold"):
        return await _eval_ma1592_hold(
            kiwoom_api,
            settings,
            stock_code,
            current_price,
            change_rate,
            ctx=ctx,
            now=now,
            skip_time_check=skip_time_check,
        )
    if pack in ("ma1592_scale", "ma1592_scale_in", "ma1590_scale", "ma1590_scale_in"):
        return await _eval_ma1592_scale_leg(
            kiwoom_api,
            settings,
            stock_code,
            current_price,
            ctx=ctx,
            now=now,
        )
    return await _eval_legacy_momentum(kiwoom_api, settings, stock_code, current_price)


async def _eval_ma1592_hold(
    kiwoom_api,
    settings: AutoTradeSettings,
    stock_code: str,
    current_price: int,
    change_rate: Optional[float] = None,
    *,
    ctx: Optional[Dict[str, Any]] = None,
    now: Optional[datetime] = None,
    skip_time_check: bool = False,
) -> Tuple[bool, str]:
    """L3: L2 장부 종목 — 3분봉 GC(EMA15>EMA92) 확인 후 1차(15%) 분할매수."""
    from utils.ma1592 import (
        build_buy_additional_data,
        chart_tf_interval_minutes,
        compute_bar_ma,
        compute_prev_high_bars,
        evaluate_setup_on_bar,
        get_universe_store,
        is_golden_cross_bar,
        normalize_chart_tf,
        params_from_settings,
        release_stale_wait_hold,
        scale_leg_qty,
        size_position,
    )
    from utils.ema_fractal import drop_forming_minute_bar

    if not skip_time_check:
        ok, reason = allows_strategy_new_buy(settings, "ma1592", now=now)
        if not ok:
            return False, reason or "MA1592 시간 외"
    if not getattr(settings, "use_ma1592", False):
        return False, "MA1592 탈락: 전략 비활성"
    if current_price is None or int(current_price) <= 0:
        return False, "MA1592 대기: 현재가 없음"

    ctx = ctx if isinstance(ctx, dict) else {}
    store = get_universe_store()
    row = store.get(stock_code)
    if not row or row.state not in ("GC_WATCH", "WAIT_HOLD"):
        return False, "MA1592 탈락: L2 장부 없음"

    p = params_from_settings(settings)
    if str(p.get("hold_mode") or "scale_in_gc").strip().lower() == "scale_in_gc":
        if release_stale_wait_hold(stock_code, store=store):
            row = store.get(stock_code) or row
            logger.info(f"📈 [MA1592] 1차 미체결 → 재관찰 GC_WATCH {stock_code}")
    entry_trigger = str(p.get("entry_trigger") or "gc_above").strip().lower()
    exec_tf = normalize_chart_tf(p.get("exec_tf") or "3M")
    interval_min = chart_tf_interval_minutes(exec_tf)
    ttl = float(getattr(Config, "MA1592_CHART_CACHE_TTL", 60) or 60)
    # EMA92 시드용 — 최소 ~100봉
    raw_bars = await kiwoom_api.get_stock_chart_data(
        stock_code, exec_tf, max_bars=150, cache_ttl_sec=ttl,
        allow_off_hours=True,  # NXT 애프터마켓(15:30~20:00)에도 분봉 조회 허용
    )
    bars = drop_forming_minute_bar(raw_bars or [], now=now, interval_minutes=interval_min)
    ma_slow = int(p.get("ma_slow") or 92)
    if not bars or len(bars) < ma_slow:
        return False, f"MA1592 대기: {exec_tf}봉 부족(EMA92)"

    closes = []
    highs = []
    for b in bars:
        try:
            c = float(b.get("close") or 0)
            h = float(b.get("high") or 0)
        except (TypeError, ValueError):
            c, h = 0.0, 0.0
        if c > 0:
            closes.append(c)
        if h > 0:
            highs.append(h)

    ma_type = str(p.get("ma_type") or "ema")
    ma15, ma92, ma15_prev, ma92_prev = compute_bar_ma(
        closes,
        fast=int(p.get("ma_fast") or 15),
        slow=ma_slow,
        ma_type=ma_type,
    )
    if ma15 is None or ma92 is None:
        return False, "MA1592 대기: EMA 계산 불가"

    # gc_above: EMA15≤EMA92이면 즉시 폐기.
    if entry_trigger in ("gc_above", "gc", "gc_confirm") and float(ma15) <= float(ma92):
        store.set_state(stock_code, "DONE")
        logger.info(f"📈 [MA1592] 탈락 {stock_code}: EMA15≤EMA92 (데드크로스)")
        return False, "MA1592 탈락: NO_GC"

    # GC_WATCH 진입 직후 첫 평가에서 교차 확정 로그(선택)
    if row.state == "GC_WATCH" and int(row.hold_ok_bars or 0) == 0:
        gc_ok, gc_code = is_golden_cross_bar(
            float(ma15), float(ma92), ma15_prev, ma92_prev,
            require_slope_up=bool(p.get("require_ma_slope_up")),
        )
        ctx["ma1592_gc"] = {"ok": gc_ok, "code": gc_code}

    bar = bars[-1]
    already = bool(ctx.get("already_in_position"))
    result = evaluate_setup_on_bar(
        row, bar, float(ma15), ma92=float(ma92),
        ma15_prev=ma15_prev, ma92_prev=ma92_prev,
        closes=closes,
        params=p, already_in_position=already,
    )
    row.ma15 = float(ma15)
    row.ma92 = float(ma92)
    store.upsert(row)
    ctx["ma1592_checks"] = {
        "state": row.state,
        "hold_ok_bars": row.hold_ok_bars,
        "reason_code": result.get("reason_code"),
        "ma15": float(ma15),
        "ma92": float(ma92),
        "ma_type": ma_type,
        "ma_source": "bar",
        "exec_tf": exec_tf,
        "hold_mode": p.get("hold_mode"),
        "entry_trigger": entry_trigger,
        "entry_leg": result.get("entry_leg") or 1,
    }
    ctx["gate_pack"] = "ma1592_hold"

    if result.get("status") == "fail":
        code = result.get("reason_code") or "FAIL"
        if code in ("MA92_BREAK_PRE", "SETUP_EXPIRED", "FAR_FROM_GC", "BELOW_MA92", "MA15_BREAK_PRE", "TREND_LOST", "GC_STALE"):
            store.set_state(stock_code, "DONE")
        logger.info(f"📈 [MA1592] 탈락 {stock_code}: {result.get('reason')} ({code})")
        return False, f"MA1592 탈락: {result.get('reason')}"

    if not result.get("buy"):
        reason = str(result.get("reason") or "MA1592 대기")
        logger.debug(f"📈 [MA1592] 대기 {stock_code}: {reason}")
        return False, f"MA1592 대기: {reason}"

    prev_high = compute_prev_high_bars(
        highs, int(p.get("prev_high_lookback_bars") or 90),
    ) or int(row.prev_high or 0)
    equity = float(ctx.get("equity") or ctx.get("deposit") or 10_000_000)
    max_invest = int(getattr(settings, "ma1592_max_invest_amount", None) or 0)
    sizing = size_position(
        equity,
        int(current_price),
        float(ma15),
        ma92=float(ma92),
        risk_per_trade_pct=float(p["risk_per_trade_pct"]),
        stop_pct=float(p["stop_pct"]),
        hard_break_pct=float(p["hard_break_pct"]),
        max_invest_amount=max_invest,
        tp1_frac=float(p["tp1_frac"]),
    )
    full_qty = int(sizing.get("qty") or 0)
    if full_qty <= 0:
        return False, "MA1592 탈락: RISK_LIMIT"

    entry_leg = int(result.get("entry_leg") or 1)
    if entry_leg <= 1 and not already:
        from core.models import get_db

        for db in get_db():
            if not is_strategy_slot_available(settings, db, "ma1592", for_new_signal=True):
                used = _count_strategy_slots(db, "ma1592")
                lim = effective_ma1592_max_slots(settings)
                return False, f"MA1592 탈락: 슬롯 포화 ({used}/{lim})"
            break
    leg_qty = scale_leg_qty(full_qty, entry_leg, p) if str(p.get("hold_mode")) == "scale_in_gc" else full_qty
    if leg_qty <= 0:
        return False, "MA1592 탈락: RISK_LIMIT"

    meta = build_buy_additional_data(
        row,
        entry=int(current_price),
        ma15=float(ma15),
        ma92=float(ma92),
        prev_high=int(prev_high or 0),
        sizing=sizing,
        params=p,
        entry_leg=entry_leg,
        suggested_qty=leg_qty,
        reason=str(result.get("reason") or "SCALE_LEG1"),
    )
    for k, v in meta.items():
        ctx[k] = v
    row.prev_high = int(prev_high or 0)
    row.tp1_price = int(meta["tp1_price"])
    row.planned_qty = full_qty
    # 1차 신호 중복 방지 — 체결 전 WAIT_HOLD, 체결 시 MANAGE_FULL
    if str(p.get("hold_mode")) == "scale_in_gc" and row.state == "GC_WATCH":
        row.state = "WAIT_HOLD"
    store.upsert(row)
    logger.info(
        f"📈 [MA1592] BUY {stock_code}: LEG{entry_leg} · "
        f"EMA15={ma15:.0f} EMA92={ma92:.0f} · tf={exec_tf} · trigger={entry_trigger} · 전고={prev_high} · "
        f"qty={leg_qty}/{full_qty}"
    )
    return True, f"MA1592 게이트 통과: LEG{entry_leg}"


async def _eval_ma1592_scale_leg(
    kiwoom_api,
    settings: AutoTradeSettings,
    stock_code: str,
    current_price: int,
    *,
    ctx: Optional[Dict[str, Any]] = None,
    now: Optional[datetime] = None,
) -> Tuple[bool, str]:
    """보유 중 MA1592 2·3차 (15분봉 이격·눌림)."""
    from utils.ma1592 import (
        build_buy_additional_data,
        compute_bar_ma,
        evaluate_scale_add_on_15m,
        get_universe_store,
        params_from_settings,
        scale_leg_qty,
        size_position,
    )
    from utils.ema_fractal import drop_forming_minute_bar, ema_series

    if not getattr(settings, "use_ma1592", False):
        return False, "MA1592 탈락: 전략 비활성"
    p = params_from_settings(settings)
    if str(p.get("hold_mode") or "") != "scale_in_gc":
        return False, "MA1592 대기: 분할모드 아님"

    store = get_universe_store()
    row = store.get(stock_code)
    if not row or row.state not in ("MANAGE_FULL", "MANAGE_HALF"):
        return False, "MA1592 탈락: 보유 장부 없음"
    if int(row.entry_leg or 0) < 1:
        return False, "MA1592 대기: 1차 미반영"
    if int(row.entry_leg or 0) >= 3:
        return False, "MA1592 대기: 분할 완료"

    ok, reason = allows_strategy_new_buy(settings, "ma1592", now=now)
    if not ok:
        return False, reason or "MA1592 시간 외"

    ctx = ctx if isinstance(ctx, dict) else {}
    ttl = float(getattr(Config, "MA1592_CHART_CACHE_TTL", 60) or 60)
    raw_15 = await kiwoom_api.get_stock_chart_data(
        stock_code, "15M", max_bars=120, cache_ttl_sec=ttl,
        allow_off_hours=True,  # NXT 애프터마켓(15:30~20:00)에도 15분봉 조회 허용
    )
    bars = drop_forming_minute_bar(raw_15 or [], now=now, interval_minutes=15)
    if not bars or len(bars) < 20:
        return False, "MA1592 대기: 15분봉 부족"

    closes = []
    for b in bars:
        try:
            c = float(b.get("close") or 0)
        except (TypeError, ValueError):
            c = 0.0
        if c > 0:
            closes.append(c)
    if len(closes) < int(p.get("ma_fast") or 15):
        return False, "MA1592 대기: EMA15 부족"

    ema_vals = ema_series(closes, int(p.get("ma_fast") or 15))
    ma15 = 0.0
    for v in reversed(ema_vals or []):
        if v is not None and float(v) > 0:
            ma15 = float(v)
            break
    if ma15 <= 0:
        # fallback compute_bar_ma
        ma15_t, _, _, _ = compute_bar_ma(closes, fast=15, slow=min(90, len(closes)), ma_type="ema")
        ma15 = float(ma15_t or 0)
    if ma15 <= 0:
        return False, "MA1592 대기: EMA15 계산 불가"

    ma92 = float(row.ma92 or 0)
    slow = int(p.get("ma_slow") or 92)
    if len(closes) >= slow:
        ema92_vals = ema_series(closes, slow)
        for v in reversed(ema92_vals or []):
            if v is not None and float(v) > 0:
                ma92 = float(v)
                break

    result = evaluate_scale_add_on_15m(row, bars, ma15, ma92=ma92, params=p)
    store.upsert(row)
    ctx["ma1592_scale"] = {
        "entry_leg": row.entry_leg,
        "gap_pct": result.get("gap_pct"),
        "scale_ok_bars": result.get("scale_ok_bars"),
        "reason": result.get("reason"),
        "ma15_15m": ma15,
        "ma92_15m": ma92,
    }
    if not result.get("buy"):
        return False, f"MA1592 대기: {result.get('reason')}"

    next_leg = int(result.get("entry_leg") or 0)
    full_qty = int(row.planned_qty or 0)
    if full_qty <= 0:
        equity = float(ctx.get("equity") or ctx.get("deposit") or 10_000_000)
        max_invest = int(getattr(settings, "ma1592_max_invest_amount", None) or 0)
        sizing = size_position(
            equity,
            int(current_price or 0),
            ma15,
            ma92=float(row.ma92 or 0),
            risk_per_trade_pct=float(p["risk_per_trade_pct"]),
            stop_pct=float(p["stop_pct"]),
            hard_break_pct=float(p["hard_break_pct"]),
            max_invest_amount=max_invest,
            tp1_frac=float(p["tp1_frac"]),
        )
        full_qty = int(sizing.get("qty") or 0)
        row.planned_qty = full_qty
    else:
        frac = float(p.get("tp1_frac") or 0)
        qty_tp1 = 0
        if frac > 0 and full_qty >= 2:
            qty_tp1 = max(1, int(full_qty * frac))
            qty_tp1 = min(qty_tp1, full_qty - 1)
        sizing = {
            "qty": full_qty,
            "qty_tp1": qty_tp1,
            "stop_price": int(row.entry_price or current_price or 0),
        }

    leg_qty = scale_leg_qty(full_qty, next_leg, p)
    if leg_qty <= 0:
        return False, "MA1592 탈락: 분할수량 0"

    meta = build_buy_additional_data(
        row,
        entry=int(current_price or 0),
        ma15=float(row.ma15 or ma15),
        ma92=float(row.ma92 or 0),
        prev_high=int(row.prev_high or 0),
        sizing=sizing,
        params=p,
        entry_leg=next_leg,
        suggested_qty=leg_qty,
        reason=str(result.get("reason") or f"SCALE_LEG{next_leg}"),
    )
    for k, v in meta.items():
        ctx[k] = v
    store.upsert(row)
    logger.info(
        f"📈 [MA1592] ADD LEG{next_leg} {stock_code}: qty={leg_qty}/{full_qty} · {result.get('reason')}"
    )
    return True, f"MA1592 게이트 통과: LEG{next_leg}"


async def _eval_ema_fractal_pullback(
    kiwoom_api,
    settings: AutoTradeSettings,
    stock_code: str,
    current_price: int,
    change_rate: Optional[float] = None,
    *,
    ctx: Optional[Dict[str, Any]] = None,
    now: Optional[datetime] = None,
    skip_time_check: bool = False,
) -> Tuple[bool, str]:
    """1분 EMA 정배열 + 확정 프랙탈 + 20EMA 종가 재돌파. 미충족은 대기(WATCHING)."""
    from utils.ema_fractal import (
        drop_forming_minute_bar,
        evaluate_fractal_setup,
        is_fractal_fail_reason,
    )

    if not skip_time_check:
        ok, reason = allows_strategy_new_buy(settings, "fractal", now=now)
        if not ok:
            return False, reason or "프랙탈 시간 외"
    if not getattr(settings, "use_fractal", False):
        return False, "프랙탈 탈락: 전략 비활성"
    if current_price is None or int(current_price) <= 0:
        return False, "프랙탈 대기: 현재가 없음"

    ctx = ctx if isinstance(ctx, dict) else {}
    timeout_min = int(getattr(settings, "fractal_watching_timeout_min", None) or 15)
    started = ctx.get("watching_started_at") or ctx.get("detected_at")
    if started and timeout_min > 0:
        try:
            if isinstance(started, str):
                started_dt = datetime.fromisoformat(started.replace("Z", "+00:00"))
            else:
                started_dt = started
            age_min = (as_kst(now) - as_kst(started_dt)).total_seconds() / 60.0
            if age_min > timeout_min:
                return False, f"프랙탈 탈락: 관찰시간 초과({timeout_min}분)"
        except Exception:
            pass

    ttl = float(getattr(Config, "FRACTAL_CHART_CACHE_TTL", 45) or 45)
    raw = await kiwoom_api.get_stock_chart_data(
        stock_code, "1M", max_bars=130, cache_ttl_sec=ttl,
    )
    bars = drop_forming_minute_bar(raw or [], now=now)
    setup = evaluate_fractal_setup(
        bars,
        lookback=20,
        stop_ema_period=int(getattr(settings, "fractal_stop_ema", None) or 50),
        stop_ticks=int(getattr(settings, "fractal_stop_tick_buffer", None) or 1),
        rr=float(getattr(settings, "fractal_rr", None) or 1.5),
    )
    ctx["fractal_checks"] = setup.get("checks")
    ctx["gate_pack"] = "ema_fractal_pullback"
    if setup.get("status") == "pass":
        ctx["stop_price"] = setup.get("stop_price")
        ctx["take_profit_price"] = setup.get("take_profit_price")
        ctx["ema50_at_entry"] = setup.get("ema50_at_entry")
        ctx["fractal_rr"] = setup.get("rr")
        ctx["order_ready"] = True
        logger.info(f"📈 [프랙탈] {stock_code}: {setup.get('reason')}")
        return True, str(setup.get("reason") or "프랙탈 게이트 통과")
    reason = str(setup.get("reason") or "프랙탈 대기")
    if is_fractal_fail_reason(reason) or setup.get("status") == "fail":
        logger.info(f"📈 [프랙탈] 탈락 {stock_code}: {reason}")
        return False, reason
    logger.debug(f"📈 [프랙탈] 대기 {stock_code}: {reason}")
    return False, reason


async def _eval_jongga(
    kiwoom_api,
    settings: AutoTradeSettings,
    stock_code: str,
    current_price: int,
    change_rate: Optional[float] = None,
    *,
    ctx: Optional[Dict[str, Any]] = None,
    now: Optional[datetime] = None,
    skip_time_check: bool = False,
) -> Tuple[bool, str]:
    """종가배팅: 시간창·후보 소속만 확인 (테마/스코어는 스캐너에서 확정)."""
    if not skip_time_check:
        ok, reason = allows_strategy_new_buy(settings, "jongga", now=now)
        if not ok:
            return False, reason or "종가배팅 시간 외"
    if not getattr(settings, "use_jongga", False):
        return False, "종가배팅 비활성"
    if current_price is None or int(current_price) <= 0:
        return False, "현재가 없음"
    ctx = ctx if isinstance(ctx, dict) else {}
    code = str(stock_code or "").replace("A", "").zfill(6)
    allowed_codes = ctx.get("jongga_candidate_codes")
    if allowed_codes is not None:
        norm = {
            str(c or "").replace("A", "").zfill(6)
            for c in (allowed_codes or [])
            if c
        }
        if code not in norm:
            return False, "종가배팅 후보 아님"
    if ctx.get("theme"):
        ctx.setdefault("jongga_theme", ctx.get("theme"))
    return True, "종가배팅 게이트 통과"


async def check_entry_gate(
    kiwoom_api,
    settings: AutoTradeSettings,
    stock_code: str,
    current_price: int,
    *,
    skip_volume_ratio: bool = False,
    skip_day_position: bool = False,
) -> Tuple[bool, str]:
    """진입 타이밍 게이트 (legacy_momentum). use_entry_gate=False면 항상 통과."""
    return await _eval_legacy_momentum(
        kiwoom_api,
        settings,
        stock_code,
        current_price,
        skip_volume_ratio=skip_volume_ratio,
        skip_day_position=skip_day_position,
    )


async def fetch_entry_gate_context(
    kiwoom_api,
    stock_code: str,
    current_price: int,
    today_str: Optional[str] = None,
) -> Dict[str, Any]:
    """진입 게이트 평가용 당일 컨텍스트."""
    today_str = today_str or kst_date_str()
    code = getattr(kiwoom_api, "normalize_stock_code", lambda c: c)(stock_code)
    ctx: Dict[str, Any] = {}
    daily_bars = await kiwoom_api.get_stock_chart_data(code, "1D")
    if not daily_bars:
        return ctx
    today_bar = None
    prev_bar = None
    for bar in reversed(daily_bars):
        ts = str(bar.get("timestamp", ""))[:10]
        if ts == today_str:
            today_bar = bar
            break
    if not today_bar:
        today_bar = daily_bars[-1]
    for bar in reversed(daily_bars):
        ts = str(bar.get("timestamp", ""))[:10]
        if ts != str(today_bar.get("timestamp", ""))[:10]:
            prev_bar = bar
            break
    ctx["day_open"] = int(today_bar.get("open") or 0)
    ctx["day_high"] = int(today_bar.get("high") or current_price)
    ctx["day_low"] = int(today_bar.get("low") or current_price)
    ctx["day_volume"] = int(today_bar.get("volume") or 0)
    ctx["prev_volume"] = int(prev_bar.get("volume") or 0) if prev_bar else 0
    ctx["prev_close"] = int(prev_bar.get("close") or 0) if prev_bar else 0
    ctx["rsi14"] = compute_legacy_rsi14(daily_bars, current_price=current_price)
    minute_bars = await kiwoom_api.get_stock_chart_data(code, VWAP_BAR_INTERVAL)
    ctx["vwap"] = _compute_vwap(minute_bars, today_str)
    return ctx


def _compute_vwap(minute_bars: List[Dict[str, Any]], today_str: str) -> Optional[float]:
    if not minute_bars:
        return None
    total_pv = 0
    total_v = 0
    for bar in minute_bars:
        ts = str(bar.get("timestamp", ""))[:10]
        if ts != today_str:
            continue
        vol = int(bar.get("volume") or 0)
        price = int(bar.get("close") or 0)
        if vol > 0 and price > 0:
            total_pv += price * vol
            total_v += vol
    if total_v <= 0:
        return None
    return total_pv / total_v
