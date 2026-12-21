"""전략별 보유 슬롯 집계·동시 보유 한도·전략 매수 시간창 판정."""
from __future__ import annotations

from datetime import datetime, time as dt_time, timedelta
from typing import Any, Dict, Optional, Tuple
from sqlalchemy.orm import Session
from core.config import Config, get_account_mode
from core.models import AutoTradeSettings
from utils.market_hours import is_krx_trading_day, trading_day_block_reason
from utils.datetime_kst import as_kst, utc_now_naive
from utils.auto_trade_sizing import (
    effective_breakout_max_slots,
    effective_fractal_max_slots,
    effective_jongga_max_slots,
    effective_legacy_max_slots,
    effective_ma1592_max_slots,
    effective_rwm_max_slots,
    effective_sangtta_max_slots,
)



def in_trade_hours(settings: AutoTradeSettings, now: Optional[datetime] = None) -> bool:
    """레거시(거래대금·스크리너) 신규매수 시간창."""
    kst = as_kst(now)
    if not is_krx_trading_day(kst):
        return False
    try:
        sh, sm = map(int, (settings.trade_start_time or "10:00").split(":"))
        eh, em = map(int, (settings.trade_end_time or "15:20").split(":"))
        in_window = dt_time(sh, sm) <= kst.time() <= dt_time(eh, em)
    except Exception:
        in_window = True
    if in_window:
        return True
    return bool(getattr(Config, "ALLOW_OUT_OF_MARKET_TRADING", False))


def parse_signal_meta(signal) -> Dict[str, Any]:
    """PendingBuySignal.additional_data JSON 파싱."""
    raw = getattr(signal, "additional_data", None)
    if not raw:
        return {}
    if isinstance(raw, dict):
        return raw
    try:
        import json
        return json.loads(raw) if isinstance(raw, str) else {}
    except Exception:
        return {}


def classify_breakout_wait_kind(reason: str) -> Optional[str]:
    """게이트 실패 사유 → WATCHING wait_kind. None이면 관측 대상 아님(즉시 탈락)."""
    r = str(reason or "")
    if "MA20 유예" in r or "유예 대기" in r:
        return "ma20_grace"
    if "진입 확인 대기" in r:
        return "entry_confirm"
    if "HOLD 대기" in r:
        return "hold"
    return None


def is_breakout_watching_reason(reason: str) -> bool:
    return classify_breakout_wait_kind(reason) is not None


# ORDERED 신호가 이 시간을 넘기면 슬롯에서 제외·FAILED 처리
STALE_BUY_ORDERED_MINUTES = 45
# 주문 직후~포지션 생성 전 in-flight ORDERED만 슬롯에 잠깐 포함
IN_FLIGHT_BUY_ORDERED_MINUTES = 15
# WATCHING 장기 방치 정리 (차트 재평가로 만료되지 않은 경우)
STALE_WATCHING_HOURS = 6


def prune_stale_buy_slot_reservations(session: Session) -> int:
    """미체결·만료 매수 신호 정리 — 동시보유 슬롯 누수 방지. WATCHING은 슬롯 외이지만 장기 방치 정리."""
    from core.models import PendingBuySignal, Position

    account_mode = get_account_mode()
    now = utc_now_naive()
    stale_cutoff = now - timedelta(minutes=STALE_BUY_ORDERED_MINUTES)
    watching_cutoff = now - timedelta(hours=STALE_WATCHING_HOURS)
    holding_codes = {
        (position.stock_code or "").strip()
        for position in session.query(Position).filter(Position.status == "HOLDING").all()
        if getattr(position, "account_mode", None) in (None, account_mode)
        and position.stock_code
    }
    n = 0
    open_sigs = session.query(PendingBuySignal).filter(
        PendingBuySignal.status.in_(["PENDING", "PROCESSING", "ORDERED", "WATCHING"]),
    ).all()
    for sig in open_sigs:
        if getattr(sig, "account_mode", None) not in (None, account_mode):
            continue
        code = (sig.stock_code or "").strip()
        if sig.status == "WATCHING":
            if sig.detected_at and sig.detected_at < watching_cutoff:
                sig.status = "EXPIRED"
                sig.failure_reason = "관측 만료(장기 미해소)"
                n += 1
            continue
        if code in holding_codes:
            if sig.status == "ORDERED":
                sig.status = "FILLED"
                sig.failure_reason = None
                n += 1
            continue
        if sig.status in ("ORDERED", "PROCESSING") and sig.detected_at < stale_cutoff:
            sig.status = "FAILED"
            sig.failure_reason = "슬롯 정리(미체결·만료)"
            n += 1
        elif sig.status == "PENDING" and sig.detected_at < now - timedelta(hours=24):
            sig.status = "EXPIRED"
            sig.failure_reason = "슬롯 정리(만료)"
            n += 1
    if n:
        session.flush()
    return n


def describe_open_position_slots(session: Session) -> Dict[str, int]:
    """슬롯 구성(보유·대기) — 로그/디버그용."""
    from core.models import PendingBuySignal, Position

    account_mode = get_account_mode()
    holding_codes = {
        (position.stock_code or "").strip()
        for position in session.query(Position).filter(Position.status == "HOLDING").all()
        if getattr(position, "account_mode", None) in (None, account_mode)
        and position.stock_code
    }
    in_flight_cutoff = utc_now_naive() - timedelta(minutes=IN_FLIGHT_BUY_ORDERED_MINUTES)
    reserved: set = set()
    for sig in session.query(PendingBuySignal).filter(
        PendingBuySignal.status.in_(["PENDING", "PROCESSING", "ORDERED"]),
    ).all():
        if getattr(sig, "account_mode", None) not in (None, account_mode):
            continue
        if parse_signal_meta(sig).get("is_add_buy"):
            continue
        code = (sig.stock_code or "").strip()
        if not code or code in holding_codes:
            continue
        if sig.status == "ORDERED" and sig.detected_at < in_flight_cutoff:
            continue
        reserved.add(code)
    return {
        "holdings": len(holding_codes),
        "reserved": len(reserved),
        "total": len(holding_codes) + len(reserved),
    }


def count_open_position_slots(session: Session) -> int:
    """보유(HOLDING) + 신규 매수 대기·진행 슬롯 수."""
    return describe_open_position_slots(session)["total"]


def max_concurrent_positions_limit(settings: AutoTradeSettings) -> int:
    return int(getattr(settings, "max_concurrent_positions", None) or 0)


def is_max_concurrent_positions_reached(
    settings: AutoTradeSettings,
    session: Session,
    *,
    for_new_signal: bool = False,
) -> bool:
    """동시 보유 한도 도달 여부.

    for_new_signal=True  → 스캐너: 슬롯 >= limit 이면 신호 생성 불가
    for_new_signal=False → 실행기: 슬롯 > limit 이면 매수 불가 (정확히 limit 슬롯은 허용)
    """
    limit = max_concurrent_positions_limit(settings)
    if limit <= 0:
        return False
    slots = count_open_position_slots(session)
    if for_new_signal:
        return slots >= limit
    return slots > limit


def _normalize_strategy_key(strategy_key: str) -> str:
    sk = (strategy_key or "legacy").strip()
    if sk == "ma1590":
        return "ma1592"
    return sk


def _count_strategy_slots(session: Session, strategy_key: str) -> int:
    """전략별 점유 슬롯 수 (HOLDING + 신규매수 예약).

    - 해당 strategy_key HOLDING 종목만 카운트
    - 대기 신호는 종목코드 기준 중복 제거
    - 이미 HOLDING인 종목·추가매수·만료 ORDERED는 제외
    """
    from core.models import PendingBuySignal, Position

    strategy_key = _normalize_strategy_key(strategy_key)
    account_mode = get_account_mode()
    holding_codes = {
        (p.stock_code or "").strip()
        for p in session.query(Position).filter(Position.status == "HOLDING").all()
        if getattr(p, "account_mode", None) in (None, account_mode)
        if _normalize_strategy_key(getattr(p, "strategy_key", None) or "legacy") == strategy_key
        and (p.stock_code or "").strip()
    }
    in_flight_cutoff = utc_now_naive() - timedelta(minutes=IN_FLIGHT_BUY_ORDERED_MINUTES)
    reserved: set = set()
    for sig in session.query(PendingBuySignal).filter(
        PendingBuySignal.status.in_(["PENDING", "PROCESSING", "ORDERED"]),
    ).all():
        if getattr(sig, "account_mode", None) not in (None, account_mode):
            continue
        meta = parse_signal_meta(sig)
        if _normalize_strategy_key(meta.get("strategy") or "legacy") != strategy_key:
            continue
        if meta.get("is_add_buy"):
            continue
        code = (sig.stock_code or "").strip()
        if not code or code in holding_codes:
            continue
        if sig.status == "ORDERED" and sig.detected_at and sig.detected_at < in_flight_cutoff:
            continue
        reserved.add(code)
    return len(holding_codes) + len(reserved)


def is_strategy_slot_available(
    settings: AutoTradeSettings,
    session: Session,
    strategy_key: str,
    *,
    for_new_signal: bool = True,
) -> bool:
    """전략별 슬롯 여유 확인. 전략별 제한이 없으면 True 반환.

    for_new_signal=True  → 스캐너: 새 신호 생성 전, count < limit
    for_new_signal=False → 실행기: 현재 신호가 이미 예약에 포함되므로 count <= limit 허용
    """
    if not strategy_key:
        return True
    strategy_key = _normalize_strategy_key(strategy_key)
    if strategy_key == "legacy":
        limit = effective_legacy_max_slots(settings)
        if limit <= 0:
            return True
        count = _count_strategy_slots(session, strategy_key)
        return count < limit if for_new_signal else count <= limit
    if strategy_key == "sangtta":
        limit = effective_sangtta_max_slots(settings)
        if limit <= 0:
            return True
        count = _count_strategy_slots(session, strategy_key)
        return count < limit if for_new_signal else count <= limit
    if strategy_key == "breakout":
        limit = effective_breakout_max_slots(settings)
        if limit <= 0:
            return True
        count = _count_strategy_slots(session, strategy_key)
        return count < limit if for_new_signal else count <= limit
    if strategy_key == "jongga":
        limit = effective_jongga_max_slots(settings)
        if limit <= 0:
            return True
        count = _count_strategy_slots(session, strategy_key)
        return count < limit if for_new_signal else count <= limit
    if strategy_key == "fractal":
        limit = effective_fractal_max_slots(settings)
        if limit <= 0:
            return True
        count = _count_strategy_slots(session, strategy_key)
        return count < limit if for_new_signal else count <= limit
    if strategy_key == "ma1592":
        limit = effective_ma1592_max_slots(settings)
        if limit <= 0:
            return True
        count = _count_strategy_slots(session, strategy_key)
        return count < limit if for_new_signal else count <= limit
    if strategy_key == "rwm_bowl":
        limit = effective_rwm_max_slots(settings)
        if limit <= 0:
            return True
        count = _count_strategy_slots(session, strategy_key)
        return count < limit if for_new_signal else count <= limit
    return True


def allows_strategy_new_buy(
    settings: Optional[AutoTradeSettings],
    strategy_key: Optional[str],
    now: Optional[datetime] = None,
    *,
    is_add_buy: bool = False,
) -> Tuple[bool, Optional[str]]:
    """전략별 매수 시간 허용 여부. (허용, 차단사유)."""
    if not settings:
        return False, "자동매매 설정 없음"
    strategy_key = _normalize_strategy_key(strategy_key) if strategy_key else strategy_key
    now = as_kst(now)
    off_day = trading_day_block_reason(now)
    if off_day:
        return False, off_day
    if now.weekday() < 5 and getattr(settings, "liquidate_before_close", False):
        # 종가배팅은 동시호가(3차)까지 매수, 매수사다리는 스윙 보유 — 전역 청산시각 게이트 제외
        if strategy_key not in ("jongga", "rsi_ladder"):
            try:
                liq = getattr(settings, "liquidate_time", None) or "15:10"
                lh, lm = map(int, str(liq).split(":"))
                if now.time() >= dt_time(lh, lm):
                    return False, f"장마감 청산 시각({liq}) 이후 — 신규 매수 중단"
            except Exception:
                pass
    if strategy_key == "sangtta":
        if not getattr(settings, "use_sangtta", True):
            return False, "상따 전략 OFF"
        try:
            start = getattr(settings, "sangtta_trade_start_time", None) or "09:05"
            end = getattr(settings, "sangtta_trade_end_time", None) or "11:00"
            sh, sm = map(int, str(start).split(":"))
            eh, em = map(int, str(end).split(":"))
            in_window = dt_time(sh, sm) <= now.time() <= dt_time(eh, em)
            if not in_window:
                return False, f"상따 시간대 외 ({start}~{end})"
        except Exception:
            return False, "상따 시간 판정 오류"
        return True, None
    if strategy_key == "breakout":
        if not getattr(settings, "use_breakout", False):
            return False, "돌파 전략 OFF"
        try:
            start = getattr(settings, "breakout_trade_start_time", None) or "11:00"
            end = getattr(settings, "breakout_trade_end_time", None) or "14:30"
            sh, sm = map(int, str(start).split(":"))
            eh, em = map(int, str(end).split(":"))
            if not dt_time(sh, sm) <= now.time() <= dt_time(eh, em):
                return False, f"돌파 시간대 외 ({start}~{end})"
        except Exception:
            return False, "돌파 시간 판정 오류"
        return True, None
    if strategy_key == "ymgp":
        return False, "역매공파 전략 폐기"
    if strategy_key == "rsi_ladder":
        from utils.market_hours import RSI_LADDER_BUY_END, RSI_LADDER_BUY_START, rsi_ladder_enabled

        if not rsi_ladder_enabled():
            return False, "매수사다리 자동 감시 OFF"
        if not dt_time(*RSI_LADDER_BUY_START) <= now.time() <= dt_time(*RSI_LADDER_BUY_END):
            return False, "매수사다리 시간대 외 (09:00~15:20)"
        return True, None
    if strategy_key == "jongga":
        if not getattr(settings, "use_jongga", False):
            return False, "종가배팅 전략 OFF"
        try:
            from utils.jongga_engine import jongga_buy_window_end

            start = getattr(settings, "jongga_trade_start_time", None) or "14:30"
            end = jongga_buy_window_end(settings)
            sh, sm = map(int, str(start).split(":"))
            eh, em = map(int, str(end).split(":"))
            from datetime import timedelta
            end_dt = datetime.combine(now.date(), dt_time(eh, em), tzinfo=now.tzinfo)
            grace = end_dt + timedelta(minutes=2)
            if now.time() < dt_time(sh, sm):
                if is_add_buy:
                    from utils.jongga_engine import in_open_avg_down_window

                    if in_open_avg_down_window(now):
                        return True, None
                return False, f"종가배팅 시간대 외 ({start}~{end})"
            if now > grace:
                return False, f"종가배팅 시간대 외 ({start}~{end})"
        except Exception:
            return False, "종가배팅 시간 판정 오류"
        return True, None
    if strategy_key == "fractal":
        if not getattr(settings, "use_fractal", False):
            return False, "프랙탈 전략 OFF"
        try:
            start = getattr(settings, "fractal_trade_start_time", None) or "09:20"
            end = getattr(settings, "fractal_trade_end_time", None) or "14:50"
            sh, sm = map(int, str(start).split(":"))
            eh, em = map(int, str(end).split(":"))
            if not dt_time(sh, sm) <= now.time() <= dt_time(eh, em):
                return False, f"프랙탈 시간대 외 ({start}~{end})"
        except Exception:
            return False, "프랙탈 시간 판정 오류"
        return True, None
    if strategy_key == "ma1592":
        if not getattr(settings, "use_ma1592", False):
            return False, "MA1592 전략 OFF"
        try:
            start = getattr(settings, "ma1592_trade_start_time", None) or "09:10"
            end = getattr(settings, "ma1592_trade_end_time", None) or "15:15"
            sh, sm = map(int, str(start).split(":"))
            eh, em = map(int, str(end).split(":"))
            if not dt_time(sh, sm) <= now.time() <= dt_time(eh, em):
                return False, f"MA1592 시간대 외 ({start}~{end})"
        except Exception:
            return False, "MA1592 시간 판정 오류"
        return True, None
    if strategy_key == "rwm_bowl":
        if not getattr(settings, "use_rwm_bowl", False):
            return False, "RWM 밥그릇 전략 OFF"
        try:
            start = getattr(settings, "rwm_pb_start", None) or "09:06"
            end = getattr(settings, "rwm_pb_end", None) or "14:30"
            sh, sm = map(int, str(start).split(":"))
            eh, em = map(int, str(end).split(":"))
            # 마지막 확인봉 직후 생성된 신호가 실행기에 도달할 여유 5분
            now_min = now.hour * 60 + now.minute
            if now_min < sh * 60 + sm or now_min > eh * 60 + em + 5:
                return False, f"RWM 밥그릇 시간대 외 ({start}~{end})"
        except Exception:
            return False, "RWM 밥그릇 시간 판정 오류"
        return True, None
    # 레거시(또는 미지정) — 전역 레거시 시간창만
    if strategy_key in (None, "", "legacy") and not getattr(settings, "use_legacy", True):
        return False, "레거시 전략 OFF"
    if getattr(Config, "ALLOW_OUT_OF_MARKET_TRADING", False):
        return True, None
    if in_trade_hours(settings, now):
        return True, None
    start = settings.trade_start_time or "10:00"
    end = settings.trade_end_time or "15:20"
    return False, f"레거시 시간대 외 ({start}~{end})"
