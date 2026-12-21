"""자동매매 스캐너 공용 헬퍼 — 스캔 스로틀·대상 수 제한·전략별 스캔 요약 로그."""
from __future__ import annotations

import logging
from typing import Dict, List, Optional
from core.config import Config
from core.models import AutoTradeSettings
from utils.auto_trade_engine import effective_min_change_rate
from utils.auto_trade_activity_log import log_activity

logger = logging.getLogger(__name__)

AUTO_TRADE_CONDITION_ID = 99999  # 자동매매 스캐너 전용 condition_id


def effective_legacy_scan_limit(
    total_limit: int,
    screener_cap: int,
    reserved_count: int,
) -> int:
    """1회 스캔 총한도에서 비레거시 편입 수를 뺀 뒤 레거시(거래대금 상위) 자리.

    reserved_count: 관심·상따·돌파·프랙탈 등 이미 편입된 종목 수.
    """
    total = max(1, int(total_limit or 60))
    cap = max(0, int(screener_cap or 0))
    reserved = max(0, int(reserved_count or 0))
    return max(0, min(cap, total - reserved))


def compute_scan_throttle_sec(
    *,
    use_entry_gate: bool,
    remaining_calls: Optional[int] = None,
    seconds_until_available: float = 0.0,
    base_pause_sec: Optional[float] = None,
    min_call_interval: Optional[float] = None,
) -> float:
    """게이트/신호 평가 후 종목 간 대기초. API 여유면 짧게, 타이트하면 base.

    실제 키움 호출 간격은 rate limiter가 따로 지키므로, 여기 대기는
    손절·매수와 몫을 나누기 위한 여유다. 잔여 호출이 충분하면 거의 쉼 없이 진행.
    """
    base = float(
        base_pause_sec
        if base_pause_sec is not None
        else (getattr(Config, "SCAN_GATE_PAUSE_SEC", None) or 3.0)
    )
    if not use_entry_gate:
        base = max(0.5, base * 0.5)
    min_iv = float(
        min_call_interval
        if min_call_interval is not None
        else (getattr(Config, "API_MIN_CALL_INTERVAL", None) or 3.0)
    )
    until = max(0.0, float(seconds_until_available or 0.0))
    if until > 0.05:
        # 다음 호출이 막혀 있으면 그 시간만 맞추고 고정 base를 겹치지 않음
        return round(min(max(until, 0.3), max(base, min_iv)), 2)

    rem = remaining_calls
    if rem is None:
        return round(base, 2)
    rem = int(rem)
    if rem >= 5:
        # 분당 여유 충분 — 호출 간격의 절반 정도만 (손절 몫)
        return round(max(0.4, min_iv * 0.4), 2)
    if rem >= 3:
        return round(max(0.8, min(base, min_iv * 0.7)), 2)
    if rem >= 1:
        return round(max(1.5, min(base, min_iv)), 2)
    return round(base, 2)


def _scan_throttle_from_limiter(settings: AutoTradeSettings) -> float:
    """현재 키움 rate limiter 상태로 스캔 대기초 산출."""
    rem = None
    until = 0.0
    min_iv = None
    try:
        from api.api_rate_limiter import api_rate_limiter

        info = api_rate_limiter.get_status_info() or {}
        rem = info.get("remaining_calls")
        until = float(info.get("seconds_until_available") or 0)
        min_iv = info.get("min_call_interval")
    except Exception:
        pass
    return compute_scan_throttle_sec(
        use_entry_gate=bool(getattr(settings, "use_entry_gate", False)),
        remaining_calls=None if rem is None else int(rem),
        seconds_until_available=until,
        min_call_interval=None if min_iv is None else float(min_iv),
    )

_SCAN_STAT_LABELS = {
    "holding": "보유·대기",
    "cooldown": "쿨다운",
    "no_price": "시세없음",
    "price_cond": "등락미달",
    "gate": "게이트",
    "signal_ok": "신호생성",
    "signal_fail": "신호실패",
    "skipped": "미검사",
}

_STRATEGY_SUMMARY_ORDER = ("legacy", "sangtta", "breakout", "fractal", "jongga", "ma1592")
_STRATEGY_SUMMARY_LABELS = {
    "legacy": "거래대금 눌림목",
    "sangtta": "상따",
    "breakout": "수급 돌파",
    "fractal": "프랙탈 스캘핑",
    "jongga": "종가배팅",
    "ma1592": "15/92 홀드",
}

# API 호출·게이트 검사가 있었던 경로만 스캔 간 대기 (등락미달 등은 즉시 스킵)
_THROTTLE_REASONS = frozenset({"gate", "signal_ok", "signal_fail", "no_price"})
_DISPARITY_LOG_CONCURRENCY = 4


def _target_strategy_key(item: Dict) -> str:
    """스캔 후보 source → 전략 프로필 키."""
    src = str(item.get("source") or "scanner")
    if src == "sangtta":
        return "sangtta"
    if src == "breakout":
        return "breakout"
    if src == "jongga":
        return "jongga"
    if src == "fractal":
        return "fractal"
    if src == "ma1592":
        return "ma1592"
    return "legacy"


def _count_targets_by_strategy(targets: List[Dict]) -> Dict[str, int]:
    out: Dict[str, int] = {k: 0 for k in _STRATEGY_SUMMARY_ORDER}
    for item in targets or []:
        key = _target_strategy_key(item)
        out[key] = out.get(key, 0) + 1
    return out


def _format_pool_brief(targets_by: Dict[str, int]) -> str:
    bits = []
    for key in _STRATEGY_SUMMARY_ORDER:
        n = int(targets_by.get(key) or 0)
        if n:
            bits.append(f"{_STRATEGY_SUMMARY_LABELS[key]} {n}")
    return " · ".join(bits)


def _log_ma1592_scan_heartbeat(
    settings: AutoTradeSettings,
    targets_by: Dict[str, int],
    stats_by: Dict[str, Dict[str, int]],
    created_by: Dict[str, int],
) -> None:
    """15/92 장부 스캔 결과 — 활동 로그 필터용 한 줄 요약."""
    if not getattr(settings, "use_ma1592", False):
        return
    total = int(targets_by.get("ma1592") or 0)
    if total <= 0:
        return
    st = stats_by.get("ma1592") or {}
    wait_n = int(st.get("watching") or 0) + int(st.get("gate") or 0)
    signals = int(created_by.get("ma1592") or 0)
    msg = f"[MA1592] 15/92 장부 {total}종 검사 완료 (대기 {wait_n})"
    if signals:
        msg += f" · 신호 {signals}"
    logger.info(f"📈 [AUTO_SCANNER] {msg}")
    log_activity("SCANNER", msg, "info", strategy="ma1592")


def _format_strategy_scan_line(
    strategy_key: str,
    stats: Dict[str, int],
    total: int,
    created: int,
) -> str:
    label = _STRATEGY_SUMMARY_LABELS.get(strategy_key, strategy_key)
    parts = [f"대상 {total}"]
    for key in ("price_cond", "holding", "cooldown", "gate", "no_price", "signal_fail", "skipped"):
        n = int(stats.get(key) or 0)
        if n:
            parts.append(f"{_SCAN_STAT_LABELS[key]} {n}")
    parts.append(f"신호 {created}")
    return f"스캔 요약 · [{label}] " + " · ".join(parts)


def _format_scan_summary(
    stats: Dict[str, int],
    total: int,
    created: int,
    settings: AutoTradeSettings,
    *,
    add_created: int = 0,
    targets_by: Optional[Dict[str, int]] = None,
    stats_by: Optional[Dict[str, Dict[str, int]]] = None,
    created_by: Optional[Dict[str, int]] = None,
) -> List[str]:
    """전략별 스캔 요약 메시지 목록 (전체 1줄 + 프로필별)."""
    lines: List[str] = []
    head_parts = [f"전체 대상 {total}", f"신호 {created}"]
    if add_created:
        head_parts.append(f"(추가매수 {add_created})")
    pool = _format_pool_brief(targets_by or {})
    if pool:
        head_parts.append(pool)
    min_rate = effective_min_change_rate(settings)
    if min_rate is not None:
        head_parts.append(f"최소등락 {min_rate:g}%")
    lines.append("스캔 요약 — " + " · ".join(head_parts))

    if stats_by and created_by is not None and targets_by is not None:
        for key in _STRATEGY_SUMMARY_ORDER:
            t = int(targets_by.get(key) or 0)
            c = int(created_by.get(key) or 0)
            st = stats_by.get(key) or {}
            if t <= 0 and c <= 0:
                continue
            lines.append(_format_strategy_scan_line(key, st, t, c))
    elif total:
        # 하위 호환: 전략 분해 없이 단일 합계만
        parts = [f"대상 {total}"]
        for key in ("price_cond", "holding", "cooldown", "gate", "no_price", "signal_fail", "skipped"):
            n = stats.get(key, 0)
            if n:
                parts.append(f"{_SCAN_STAT_LABELS[key]} {n}")
        parts.append(f"신호 {created}")
        lines.append("스캔 요약 · [합계] " + " · ".join(parts))
    return lines
