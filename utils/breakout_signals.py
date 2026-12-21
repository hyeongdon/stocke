"""과매도 돌파·상따 신호 판정 — RSI, 분봉 레벨/HOLD/MA20 유예, ctx 기반 게이트 체크."""
from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
from core.models import AutoTradeSettings
from utils.datetime_kst import kst_date_str
from utils.program_net_continuation import (
    DEFAULT_LOOKBACK as PROGRAM_LOOKBACK_DEFAULT,
    DEFAULT_MIN_BUY as PROGRAM_MIN_BUY_DEFAULT,
)
from utils.strategy_slots import allows_strategy_new_buy

# 과매도 돌파 게이트 — HTS 조건식(5분 RSI)과 맞춘 분봉
BREAKOUT_BAR_INTERVAL = "5M"

# 돌파 SOFT 진입 확인 — 스캐너/관측 API 공유 (종목코드 → 연속 레벨 위 횟수)
_breakout_entry_soft_streak: Dict[str, int] = {}
# HOLD: 고가 돌파 후 다음 봉 확인 대기 (종목코드 → armed 메타)
_breakout_hold_armed: Dict[str, Dict[str, Any]] = {}

DEFAULT_BREAKOUT_HOLD_EXPIRE_BARS = 3
DEFAULT_BREAKOUT_HOLD_RSI_MIN = 30.0
DEFAULT_BREAKOUT_RSI_PERIOD = 10
# 레거시 진입 게이트 — 일봉 RSI(14)
LEGACY_RSI_PERIOD = 14


def get_breakout_entry_soft_streak(stock_code: str) -> int:
    code = str(stock_code or "").replace("A", "").zfill(6)
    return int(_breakout_entry_soft_streak.get(code) or 0)


def update_breakout_entry_soft_streak(stock_code: str, above_level: bool) -> int:
    """레벨 위면 +1, 아니면 0으로 리셋. 갱신된 streak 반환."""
    code = str(stock_code or "").replace("A", "").zfill(6)
    if not code:
        return 0
    if above_level:
        _breakout_entry_soft_streak[code] = get_breakout_entry_soft_streak(code) + 1
    else:
        _breakout_entry_soft_streak[code] = 0
    return get_breakout_entry_soft_streak(code)


def clear_breakout_entry_soft_streak(stock_code: str) -> None:
    code = str(stock_code or "").replace("A", "").zfill(6)
    _breakout_entry_soft_streak.pop(code, None)


def get_breakout_hold_armed(stock_code: str) -> Optional[Dict[str, Any]]:
    code = str(stock_code or "").replace("A", "").zfill(6)
    armed = _breakout_hold_armed.get(code)
    return dict(armed) if armed else None


def clear_breakout_hold_armed(stock_code: str) -> None:
    code = str(stock_code or "").replace("A", "").zfill(6)
    _breakout_hold_armed.pop(code, None)


def clear_breakout_entry_state(stock_code: str) -> None:
    """매수 신호 생성 후 SOFT/HOLD 메모리 초기화."""
    clear_breakout_entry_soft_streak(stock_code)
    clear_breakout_hold_armed(stock_code)


def _breakout_entry_flags(settings: AutoTradeSettings) -> Tuple[bool, bool, int, bool]:
    hard_raw = getattr(settings, "breakout_entry_hard", None)
    soft_raw = getattr(settings, "breakout_entry_soft", None)
    hold_raw = getattr(settings, "breakout_entry_hold", None)
    use_hard = True if hard_raw is None else bool(hard_raw)
    use_soft = True if soft_raw is None else bool(soft_raw)
    use_hold = True if hold_raw is None else bool(hold_raw)
    polls = int(
        getattr(settings, "breakout_entry_soft_polls", None)
        or getattr(settings, "soft_confirm_polls", None)
        or 3
    )
    return use_hard, use_soft, max(1, polls), use_hold


def compute_rsi_series(closes: List[float], period: int = 10) -> List[Optional[float]]:
    """Wilder RSI. 길이=len(closes), 초반 period개는 None."""
    n = len(closes)
    out: List[Optional[float]] = [None] * n
    period = max(1, int(period or 10))
    if n < period + 1:
        return out
    gains = 0.0
    losses = 0.0
    for i in range(1, period + 1):
        diff = float(closes[i]) - float(closes[i - 1])
        if diff >= 0:
            gains += diff
        else:
            losses -= diff
    avg_gain = gains / period
    avg_loss = losses / period
    if avg_loss <= 1e-12:
        out[period] = 100.0
    else:
        out[period] = 100.0 - (100.0 / (1.0 + avg_gain / avg_loss))
    for i in range(period + 1, n):
        diff = float(closes[i]) - float(closes[i - 1])
        gain = diff if diff > 0 else 0.0
        loss = -diff if diff < 0 else 0.0
        avg_gain = (avg_gain * (period - 1) + gain) / period
        avg_loss = (avg_loss * (period - 1) + loss) / period
        if avg_loss <= 1e-12:
            out[i] = 100.0
        else:
            out[i] = 100.0 - (100.0 / (1.0 + avg_gain / avg_loss))
    return out


def compute_legacy_rsi14(
    daily_bars: List[Dict[str, Any]],
    *,
    current_price: Optional[int] = None,
    asof_idx: Optional[int] = None,
) -> Optional[float]:
    """일봉 Wilder RSI(14). asof_idx면 그 봉까지, current_price면 해당 봉 종가 대체."""
    if not daily_bars:
        return None
    end = len(daily_bars) - 1 if asof_idx is None else int(asof_idx)
    if end < 0:
        return None
    bars = daily_bars[: end + 1]
    if len(bars) < LEGACY_RSI_PERIOD + 1:
        return None
    closes = [float(b.get("close") or 0) for b in bars]
    if current_price is not None and int(current_price) > 0:
        closes[-1] = float(current_price)
    rsi_vals = compute_rsi_series(closes, LEGACY_RSI_PERIOD)
    v = rsi_vals[-1]
    return round(float(v), 2) if v is not None else None


def _level_before_bar(
    completed: List[Dict[str, Any]],
    bar_idx: int,
    settings: AutoTradeSettings,
) -> Tuple[int, str]:
    """bar_idx 직전 구간으로 돌파 레벨 계산 (완성봉 기준)."""
    mode = str(getattr(settings, "breakout_level_mode", "prev_high") or "prev_high")
    n_bar = max(1, int(getattr(settings, "breakout_n_day", 10) or 10))
    prior = completed[:bar_idx]
    if not prior:
        return 0, mode
    if mode in ("n_day_high", "n_bar_high"):
        mode = "n_day_high"
        window = prior[-n_bar:]
        if len(window) < n_bar:
            return 0, mode
        return max(int(row.get("high") or 0) for row in window), mode
    mode = "prev_high"
    return int(prior[-1].get("high") or 0), mode


def _bar_ma20_signal(
    completed: List[Dict[str, Any]],
    bar_idx: int,
    settings: AutoTradeSettings,
) -> Tuple[bool, Optional[float]]:
    """완성봉 bar_idx 기준 MA20 상회/상향돌파 여부."""
    if bar_idx < 0 or bar_idx >= len(completed):
        return False, None
    closes = [float(r.get("close") or 0) for r in completed[: bar_idx + 1]]
    if len(closes) < 20:
        return False, None
    ma20 = sum(closes[-20:]) / 20.0
    bar = completed[bar_idx]
    confirm_open = int(bar.get("open") or 0)
    confirm_close = int(bar.get("close") or 0)
    confirm_low = int(bar.get("low") or 0)
    mode = str(getattr(settings, "breakout_ma20_mode", None) or "above").strip().lower()
    if mode not in ("above", "cross"):
        mode = "above"
    above_ok = bool(confirm_close > ma20)
    if mode == "above":
        return above_ok, ma20
    # cross
    classic = False
    if len(closes) >= 21:
        ma20_prev = sum(closes[-21:-1]) / 20.0
        prev_close = closes[-2]
        classic = bool(prev_close > 0 and prev_close <= ma20_prev and confirm_close > ma20)
    intrabar = bool(confirm_open > 0 and confirm_open <= ma20 < confirm_close)
    reclaim = bool(
        confirm_low > 0
        and confirm_low <= ma20 * 1.002
        and confirm_close > ma20
        and confirm_close > confirm_open
    )
    return bool(classic or intrabar or reclaim), ma20


def resolve_breakout_ma20_grace_from_minute_bars(
    bars: List[Dict[str, Any]],
    settings: AutoTradeSettings,
    *,
    exclude_forming: bool = True,
) -> Dict[str, Any]:
    """돌파 후 MA20 상회 유예창 (settings.breakout_ma20_grace_bars).

    - 카운트: **돌파 확인봉을 포함**한 5분 완성봉 N개 (기본 3 = 돌파 + 후속 2).
    - 통과: 창 안 어느 확인봉에서든 MA20 판정(mode) 충족 + 돌파 레벨 위 유지.
    - 대기: 레벨은 유지했으나 아직 MA20 미충족 → `ma20_grace_waiting`(매수는 보류).
    - 만료: N봉 지나도 미충족 → `ma20_grace_expired`.
    - 상속: 유예 활성 시 돌파봉에서 이미 통과한 장대·거래량을 후속봉에 적용
      (후속봉이 약해도 MA20만 따라오면 매수 가능).
    - `breakout_require_ma20_cross=False` 이면 이 로직은 비활성(빈 플래그만 반환).
    """
    grace = max(1, int(getattr(settings, "breakout_ma20_grace_bars", None) or 3))
    require = bool(getattr(settings, "breakout_require_ma20_cross", False))
    out: Dict[str, Any] = {
        "ma20_grace_bars": grace,
        "ma20_grace_waiting": False,
        "ma20_grace_active": False,
        "ma20_grace_slot": 0,
        "ma20_grace_expired": False,
        "ma20_grace_reason": "",
        "ma20_grace_breakout_level": 0,
        "ma20_grace_inherit_body_ok": False,
        "ma20_grace_inherit_volume_ok": False,
        "ma20_grace_breakout_body_pct": 0.0,
        "ma20_grace_breakout_day_volume": 0,
        "ma20_grace_breakout_prev_volume": 0,
    }
    if not require or not bars:
        return out

    rows = sorted(bars, key=lambda row: str(row.get("timestamp", "")))
    completed = rows[:-1] if exclude_forming and len(rows) >= 2 else rows
    if len(completed) < 2:
        return out

    confirm_idx = len(completed) - 1
    window_start = max(0, confirm_idx - grace + 1)
    breakout_idx: Optional[int] = None
    breakout_level = 0
    for i in range(window_start, confirm_idx + 1):
        lvl, _ = _level_before_bar(completed, i, settings)
        if lvl <= 0:
            continue
        c = int(completed[i].get("close") or 0)
        h = int(completed[i].get("high") or 0)
        body_min = float(getattr(settings, "breakout_body_pct", None) or 0.0)
        require_ma20 = True
        # 품질 모드와 동일: 장대/MA20 필수면 종가 돌파만 인정
        if body_min > 0 or require_ma20:
            broken = c > lvl
        else:
            broken = c > lvl or h > lvl
        if broken:
            breakout_idx = i
            breakout_level = lvl
            break

    if breakout_idx is None:
        return out

    slot = confirm_idx - breakout_idx + 1  # 1=돌파봉
    out["ma20_grace_slot"] = slot
    out["ma20_grace_breakout_level"] = breakout_level
    out["ma20_grace_active"] = bool(slot <= grace)

    brk = completed[breakout_idx]
    brk_open = int(brk.get("open") or 0)
    brk_close = int(brk.get("close") or 0)
    brk_body = 0.0
    if brk_open > 0 and brk_close > 0:
        brk_body = (brk_close / brk_open - 1.0) * 100.0
    body_min = float(getattr(settings, "breakout_body_pct", None) or 0.0)
    out["ma20_grace_breakout_body_pct"] = brk_body
    out["ma20_grace_inherit_body_ok"] = bool(body_min <= 0 or brk_body >= body_min)

    n_bar = max(1, int(getattr(settings, "breakout_n_day", 10) or 10))
    prior = completed[:breakout_idx]
    vol_window = prior[-n_bar:] if prior else []
    vols = [int(r.get("volume") or 0) for r in vol_window]
    positive = [v for v in vols if v > 0]
    avg_prev = (sum(positive) / len(positive)) if positive else 0.0
    brk_vol = int(brk.get("volume") or 0)
    vol_mult = float(getattr(settings, "breakout_vol_mult", 1.5) or 1.5)
    out["ma20_grace_breakout_day_volume"] = brk_vol
    out["ma20_grace_breakout_prev_volume"] = int(round(avg_prev)) if avg_prev > 0 else 0
    out["ma20_grace_inherit_volume_ok"] = bool(
        avg_prev > 0 and (brk_vol / avg_prev) >= vol_mult
    )

    confirm_ma20_ok, ma20_v = _bar_ma20_signal(completed, confirm_idx, settings)
    out["ma20_signal_ok"] = bool(confirm_ma20_ok)
    if ma20_v is not None:
        out["ma20"] = float(ma20_v)
    confirm_close = int(completed[confirm_idx].get("close") or 0)
    confirm_high = int(completed[confirm_idx].get("high") or 0)
    still_above = bool(
        breakout_level > 0
        and (confirm_close > breakout_level or confirm_high > breakout_level)
    )

    if slot > grace:
        out["ma20_grace_expired"] = True
        if not confirm_ma20_ok:
            out["ma20_grace_reason"] = f"MA20 유예 만료 ({grace}봉)"
        return out

    if confirm_ma20_ok and still_above:
        out["ma20_grace_reason"] = f"MA20 유예 내 상회 ({slot}/{grace}봉)"
        return out

    if still_above and not confirm_ma20_ok:
        out["ma20_grace_waiting"] = True
        out["ma20_grace_reason"] = f"MA20 유예 대기 ({slot}/{grace}봉)"
    return out


def resolve_breakout_hold_from_minute_bars(
    bars: List[Dict[str, Any]],
    settings: AutoTradeSettings,
    stock_code: str = "",
    *,
    update_armed: bool = True,
) -> Dict[str, Any]:
    """HOLD: 고가 돌파 → 다음봉 저가 유지 + 전봉 RSI 교차 + 현재봉 양봉.

    - 돌파: 완성봉 high > 직전 N봉(또는 직전봉) 고가
    - 구조 확인: 바로 다음 완성봉 low >= 돌파봉 low
    - 무효: 다음봉 low < 돌파봉 low, 또는 expire_bars 경과
    - RSI: **전봉**에서 임계(기본 30) 상향 교차 (직전≤임계 < 전봉)
    - 유지: **현재봉(확인봉)** 이 양봉(close>open) 이고 RSI가 임계 위 유지
    """
    code = str(stock_code or "").replace("A", "").zfill(6)
    expire = max(
        1,
        int(
            getattr(settings, "breakout_hold_expire_bars", None)
            or DEFAULT_BREAKOUT_HOLD_EXPIRE_BARS
        ),
    )
    rsi_period = max(
        2,
        int(getattr(settings, "breakout_rsi_period", None) or DEFAULT_BREAKOUT_RSI_PERIOD),
    )
    rsi_min = float(
        getattr(settings, "breakout_hold_rsi_min", None)
        if getattr(settings, "breakout_hold_rsi_min", None) is not None
        else DEFAULT_BREAKOUT_HOLD_RSI_MIN
    )

    out: Dict[str, Any] = {
        "hold_structure_ok": False,
        "hold_rsi_ok": False,
        "hold_bullish_ok": False,
        "entry_hold_ok": False,
        "hold_armed": False,
        "hold_breakout_low": 0,
        "hold_breakout_level": 0,
        "hold_breakout_ts": "",
        "hold_rsi": None,
        "hold_rsi_prev": None,
        "hold_rsi_cross_bar": None,
        "hold_rsi_min": rsi_min,
        "hold_rsi_period": rsi_period,
        "hold_expire_bars": expire,
        "hold_wait_reason": "",
    }

    if not bars:
        out["hold_wait_reason"] = "5분봉 없음(HOLD)"
        return out
    rows = sorted(bars, key=lambda row: str(row.get("timestamp", "")))
    if len(rows) < 3:
        out["hold_wait_reason"] = "5분봉 부족(HOLD)"
        return out

    # 최신봉은 형성 중일 수 있음 → 완성봉만 HOLD 판정
    completed = rows[:-1]
    n_bar = max(1, int(getattr(settings, "breakout_n_day", 10) or 10))
    mode = str(getattr(settings, "breakout_level_mode", "prev_high") or "prev_high")
    min_before = n_bar if mode in ("n_day_high", "n_bar_high") else 1

    closes = [float(row.get("close") or 0) for row in completed]
    rsi_vals = compute_rsi_series(closes, rsi_period)

    # 1) 최신 완성쌍: breakout=completed[-2], confirm=completed[-1]
    structure_ok = False
    breakout_low = 0
    breakout_level = 0
    breakout_ts = ""
    confirm_bar: Optional[Dict[str, Any]] = None
    if len(completed) >= min_before + 2:
        b_idx = len(completed) - 2
        c_idx = len(completed) - 1
        level, _ = _level_before_bar(completed, b_idx, settings)
        bo = completed[b_idx]
        cf = completed[c_idx]
        confirm_bar = cf
        bo_high = int(bo.get("high") or 0)
        bo_low = int(bo.get("low") or 0)
        cf_low = int(cf.get("low") or 0)
        if level > 0 and bo_high > level and bo_low > 0:
            breakout_low = bo_low
            breakout_level = level
            breakout_ts = str(bo.get("timestamp") or "")
            if cf_low >= bo_low:
                structure_ok = True
            else:
                out["hold_wait_reason"] = (
                    f"HOLD 무효(다음봉 저가 {cf_low:,} < 돌파봉 저가 {bo_low:,})"
                )
                if update_armed and code:
                    clear_breakout_hold_armed(code)
        elif level > 0 and bo_high <= level:
            out["hold_wait_reason"] = (
                f"HOLD 대기(직전완성 고가 {bo_high:,} ≤ 레벨 {level:,})"
            )

    # 2) 최신 완성봉만 고가 돌파 → armed (다음 봉 대기)
    armed_meta = get_breakout_hold_armed(code) if code else None
    if len(completed) >= min_before + 1:
        last_idx = len(completed) - 1
        level_l, _ = _level_before_bar(completed, last_idx, settings)
        last = completed[last_idx]
        last_high = int(last.get("high") or 0)
        last_low = int(last.get("low") or 0)
        last_ts = str(last.get("timestamp") or "")
        if level_l > 0 and last_high > level_l and last_low > 0:
            # 아직 confirm 봉이 없음(형성 중) — armed 갱신
            if not structure_ok:
                armed_meta = {
                    "level": level_l,
                    "breakout_low": last_low,
                    "bar_ts": last_ts,
                    "bars_waited": 0,
                }
                if update_armed and code:
                    _breakout_hold_armed[code] = dict(armed_meta)
                out["hold_armed"] = True
                out["hold_breakout_low"] = last_low
                out["hold_breakout_level"] = level_l
                out["hold_breakout_ts"] = last_ts
                out["hold_wait_reason"] = (
                    f"HOLD armed(고가 {last_high:,} > {level_l:,}, 다음봉 대기)"
                )

    # 3) armed 상태에서 confirm 봉이 도착했는지 (expire 포함)
    if armed_meta and not structure_ok:
        arm_ts = str(armed_meta.get("bar_ts") or "")
        arm_low = int(armed_meta.get("breakout_low") or 0)
        arm_level = int(armed_meta.get("level") or 0)
        after = [
            row for row in completed
            if str(row.get("timestamp") or "") > arm_ts
        ] if arm_ts else []
        if not after and arm_ts:
            for i, row in enumerate(completed):
                if str(row.get("timestamp") or "") == arm_ts and i + 1 < len(completed):
                    after = completed[i + 1:]
                    break
        if after:
            nxt = after[0]
            confirm_bar = nxt
            nxt_low = int(nxt.get("low") or 0)
            waited = len(after)
            if waited > expire:
                out["hold_wait_reason"] = f"HOLD 만료({waited}봉 > {expire})"
                if update_armed and code:
                    clear_breakout_hold_armed(code)
            elif nxt_low < arm_low:
                out["hold_wait_reason"] = (
                    f"HOLD 무효(다음봉 저가 {nxt_low:,} < 돌파봉 저가 {arm_low:,})"
                )
                if update_armed and code:
                    clear_breakout_hold_armed(code)
            else:
                structure_ok = True
                breakout_low = arm_low
                breakout_level = arm_level
                breakout_ts = arm_ts
                if update_armed and code:
                    clear_breakout_hold_armed(code)
        else:
            out["hold_armed"] = True
            out["hold_breakout_low"] = arm_low
            out["hold_breakout_level"] = arm_level
            out["hold_breakout_ts"] = arm_ts
            if not out["hold_wait_reason"]:
                out["hold_wait_reason"] = "HOLD armed(다음 완성봉 대기)"

    # RSI: 최근 expire봉 안에 임계 상향 교차가 있고, 현재봉 RSI가 임계 위 유지
    rsi_now = rsi_vals[-1] if rsi_vals else None
    rsi_prev_bar = rsi_vals[-2] if len(rsi_vals) >= 2 else None
    rsi_before_prev = rsi_vals[-3] if len(rsi_vals) >= 3 else None
    out["hold_rsi"] = round(float(rsi_now), 2) if rsi_now is not None else None
    out["hold_rsi_prev"] = (
        round(float(rsi_prev_bar), 2) if rsi_prev_bar is not None else None
    )
    out["hold_rsi_before_prev"] = (
        round(float(rsi_before_prev), 2) if rsi_before_prev is not None else None
    )

    rsi_cross_idx = None
    lookback = min(expire + 1, max(0, len(rsi_vals) - 1))
    # completed[-1]이 현재 확인봉이므로, 교차는 확인봉 이전~확인봉 구간에서 찾는다
    for i in range(len(rsi_vals) - 1, max(0, len(rsi_vals) - 1 - lookback) - 1, -1):
        if i <= 0:
            break
        a = rsi_vals[i - 1]
        b = rsi_vals[i]
        if a is None or b is None:
            continue
        if float(a) <= rsi_min < float(b):
            rsi_cross_idx = i
            out["hold_rsi_before_prev"] = round(float(a), 2)
            out["hold_rsi_cross_bar"] = round(float(b), 2)
            # 전봉 교차 표기용: 교차가 확인봉 직전이면 prev에 교차봉 RSI
            if i == len(rsi_vals) - 2:
                out["hold_rsi_prev"] = round(float(b), 2)
            break

    rsi_cross_recent = rsi_cross_idx is not None
    # 교차 후 확인봉까지 봉 수가 expire 이내
    if rsi_cross_recent and rsi_cross_idx is not None:
        bars_since_cross = (len(rsi_vals) - 1) - rsi_cross_idx
        if bars_since_cross > expire:
            rsi_cross_recent = False
    rsi_held = bool(rsi_now is not None and float(rsi_now) > rsi_min)
    rsi_ok = bool(rsi_cross_recent and rsi_held)
    out["hold_rsi_cross"] = rsi_cross_recent
    out["hold_rsi_ok"] = rsi_ok

    # 현재봉 양봉 유지 (close > open)
    bullish_ok = False
    if confirm_bar is None and completed:
        confirm_bar = completed[-1]
    if confirm_bar is not None:
        c_open = float(confirm_bar.get("open") or 0)
        c_close = float(confirm_bar.get("close") or 0)
        bullish_ok = c_close > c_open > 0
    out["hold_bullish_ok"] = bullish_ok

    out["hold_structure_ok"] = structure_ok
    if structure_ok:
        out["hold_breakout_low"] = breakout_low
        out["hold_breakout_level"] = breakout_level
        out["hold_breakout_ts"] = breakout_ts
        out["hold_armed"] = False

    out["entry_hold_ok"] = bool(structure_ok and rsi_ok and bullish_ok)
    if out["entry_hold_ok"]:
        out["hold_wait_reason"] = ""
    elif structure_ok:
        if not rsi_cross_recent:
            if rsi_prev_bar is None or rsi_before_prev is None:
                out["hold_wait_reason"] = "HOLD 구조 OK · RSI 교차 계산 불가"
            else:
                out["hold_wait_reason"] = (
                    f"HOLD 구조 OK · 최근 {expire}봉 내 RSI {rsi_min:g} 교차 없음"
                    f"(전봉 {float(rsi_before_prev):.1f}→{float(rsi_prev_bar):.1f})"
                )
        elif not rsi_held:
            out["hold_wait_reason"] = (
                f"HOLD 구조 OK · 현재봉 RSI 미유지"
                f"({float(rsi_now):.1f} ≤ {rsi_min:g})"
                if rsi_now is not None
                else "HOLD 구조 OK · 현재봉 RSI 없음"
            )
        elif not bullish_ok:
            out["hold_wait_reason"] = "HOLD 구조 OK · 현재봉 양봉 아님"
    return out

# 상따 게이트 패키지 sangtta_breakout 기본값 (PRD Phase1)
SANGTTA_CHANGE_MIN = 12.0
SANGTTA_CHANGE_MAX = 15.0
SANGTTA_MAX_MARKET_CAP_EOK = 3000.0
SANGTTA_OPEN_RISE_MIN_PCT = 3.0
SANGTTA_UPPER_LIMIT_MULT = 1.30  # 일반주 상한가(전일종가 대비)


def estimate_upper_limit_price(prev_close: int, *, mult: float = SANGTTA_UPPER_LIMIT_MULT) -> Optional[int]:
    """전일종가 기준 상한가 근사 (일반주 ±30%)."""
    pc = int(prev_close or 0)
    if pc <= 0:
        return None
    return max(1, int(round(pc * float(mult))))


def sangtta_band_bounds(settings: Optional[AutoTradeSettings] = None) -> Tuple[float, float]:
    lo = float(getattr(settings, "sangtta_change_min", None) or SANGTTA_CHANGE_MIN) if settings else SANGTTA_CHANGE_MIN
    hi = float(getattr(settings, "sangtta_change_max", None) or SANGTTA_CHANGE_MAX) if settings else SANGTTA_CHANGE_MAX
    if hi < lo:
        lo, hi = hi, lo
    return lo, hi


def evaluate_sangtta_breakout_from_ctx(
    settings: AutoTradeSettings,
    current_price: int,
    change_rate: Optional[float],
    ctx: Optional[Dict[str, Any]] = None,
    *,
    now: Optional[datetime] = None,
    skip_time_check: bool = False,
) -> Tuple[bool, str]:
    """sangtta_breakout AND 패키지 (동기·컨텍스트 주입 가능).

    S1 시간 / S2 등락밴드 / S3 시가 / S4·S7 상한가 미도달 / S6 유니버스는 호출측 /
    S8 VWAP은 상따에서 기본 미적용.
    """
    if ctx is None:
        ctx = {}
    if not current_price or current_price <= 0:
        return False, "현재가 없음"

    if not skip_time_check:
        ok, reason = allows_strategy_new_buy(settings, "sangtta", now)
        if not ok:
            return False, reason or "상따 시간대 외"

    band_lo, band_hi = sangtta_band_bounds(settings)
    cr = change_rate
    if cr is None and ctx.get("prev_close") and int(ctx["prev_close"]) > 0:
        cr = (current_price - int(ctx["prev_close"])) / int(ctx["prev_close"]) * 100
    if cr is None:
        return False, "등락률 없음(상따 밴드)"
    cr = float(cr)
    if cr < band_lo or cr > band_hi:
        return False, f"상따 등락 밴드 이탈 ({cr:.2f}% / {band_lo:g}~{band_hi:g}%)"

    day_open = int(ctx.get("day_open") or 0)
    if day_open > 0:
        open_chg = (current_price - day_open) / day_open * 100
        open_rise_min = float(
            getattr(settings, "sangtta_open_rise_min_pct", None) or SANGTTA_OPEN_RISE_MIN_PCT
        )
        if not (open_chg >= open_rise_min or current_price >= day_open):
            return False, f"시가 조건 미달 (시가대비 {open_chg:.2f}%, 시가 {day_open:,})"

    prev_close = int(ctx.get("prev_close") or 0)
    ul = ctx.get("upper_limit_price")
    if ul is None and prev_close > 0:
        ul = estimate_upper_limit_price(prev_close)
    if ul:
        ul = int(ul)
        if current_price >= ul:
            return False, f"상한가 진입 금지 ({current_price:,} ≥ 상한가 {ul:,})"

    max_cap = float(
        getattr(settings, "sangtta_max_market_cap", None) or SANGTTA_MAX_MARKET_CAP_EOK
    )
    mcap = ctx.get("market_cap")
    if mcap is not None:
        try:
            mcap_f = float(mcap)
        except (TypeError, ValueError):
            mcap_f = None
        if mcap_f is not None and mcap_f > max_cap:
            return False, f"시총 초과 ({mcap_f:.0f}억 > {max_cap:.0f}억)"

    return True, "상따 게이트 통과"


def _implied_prev_close(
    current_price: Optional[int],
    change_rate: Optional[float],
    prev_close: Optional[float] = None,
) -> Optional[float]:
    try:
        pc = float(prev_close or 0)
    except (TypeError, ValueError):
        pc = 0.0
    if pc > 0:
        return pc
    try:
        px = float(current_price or 0)
        cr = float(change_rate)
    except (TypeError, ValueError):
        return None
    if px <= 0 or cr <= -99.9:
        return None
    return px / (1.0 + cr / 100.0)


def _session_high_from_minute_bars(bars: Optional[List[Dict[str, Any]]]) -> int:
    today = kst_date_str()
    hi = 0
    for bar in bars or []:
        ts = str(bar.get("timestamp") or "")[:10]
        if ts != today:
            continue
        try:
            h = int(bar.get("high") or 0)
        except (TypeError, ValueError):
            h = 0
        if h > hi:
            hi = h
    return hi


def _breakout_pullback_cap(settings: AutoTradeSettings) -> float:
    raw = getattr(settings, "crash_sync_pullback_cap_pct", 2.0)
    if raw is None or raw == "":
        return 2.0
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return 2.0


def evaluate_oversold_breakout_from_ctx(
    settings: AutoTradeSettings,
    current_price: int,
    change_rate: Optional[float],
    ctx: Optional[Dict[str, Any]] = None,
    *,
    now: Optional[datetime] = None,
    skip_time_check: bool = False,
) -> Tuple[bool, str]:
    """조건식 유니버스 후보의 돌파·거래량·과열·진입확인 AND 게이트.

    진입 확인 (켜진 모드 OR):
    - HARD: 직전 완성 5분봉 종가 > 돌파 레벨 → 즉시
    - SOFT: 현재가 > 레벨이 연속 N스캔 → 통과
    - HOLD: 고가 돌파 후 다음봉 저가 ≥ 돌파봉 저가
      + 전봉 RSI 교차 + 현재봉 양봉·RSI 유지
      (HOLD 시 가격 하한은 돌파봉 저가)
    - 전부 끄면: 레벨 위 터치(기존) 동작

    ctx['gate_checks'] 에 UI용 조건별 충족 여부 목록을 채운다.
    """
    if ctx is None:
        ctx = {}
    if not current_price or current_price <= 0:
        ctx["gate_checks"] = [_gate_check("현재가", False, "없음")]
        return False, "현재가 없음"
    if not skip_time_check:
        allowed, reason = allows_strategy_new_buy(settings, "breakout", now)
        if not allowed:
            ctx["gate_checks"] = [_gate_check("시간대", False, reason or "돌파 시간대 외")]
            return False, reason or "돌파 시간대 외"

    level_price = int(ctx.get("level_price") or 0)
    level_kind = str(
        ctx.get("level_kind")
        or getattr(settings, "breakout_level_mode", "prev_high")
        or "prev_high"
    )
    if level_kind not in ("prev_high", "n_day_high", "prev_bar_high", "n_bar_high"):
        ctx["gate_checks"] = [_gate_check("레벨모드", False, level_kind)]
        return False, f"지원하지 않는 돌파 레벨 ({level_kind})"
    if level_price <= 0:
        ctx["gate_checks"] = [_gate_check("돌파레벨", False, "계산 불가")]
        return False, "돌파 레벨 계산 불가"

    use_hard, use_soft, soft_polls, use_hold = _breakout_entry_flags(settings)
    confirm_close = int(ctx.get("confirm_close") or 0)
    confirm_high = int(ctx.get("confirm_high") or 0)
    soft_streak = int(ctx.get("entry_soft_streak") or 0)
    soft_bar_streak = int(ctx.get("soft_bar_streak") or 0)
    body_min = float(getattr(settings, "breakout_body_pct", None) or 0.0)
    range_min = float(getattr(settings, "breakout_range_mult", None) or 0.0)
    require_ma20 = bool(getattr(settings, "breakout_require_ma20_cross", False))
    # 장대/MA20 품질 모드: HARD는 종가 돌파만 (고가 터치 가짜 완화)
    if body_min > 0 or require_ma20:
        hard_ok = confirm_close > level_price
    else:
        hard_ok = confirm_close > level_price or confirm_high > level_price
    # MA20 유예창: 돌파 당시 레벨 위를 유지하면 HARD 유지
    # (후속봉에서 직전고·N봉고가 레벨이 상향되어 HARD만 깨지는 것 완화)
    grace_brk_lvl = int(ctx.get("ma20_grace_breakout_level") or 0)
    if bool(ctx.get("ma20_grace_active")) and grace_brk_lvl > 0 and confirm_close > grace_brk_lvl:
        hard_ok = True
    # SOFT: 스캔 연속 OR 레벨 위 완성봉 연속 (차트 유지)
    soft_ok = soft_streak >= soft_polls or soft_bar_streak >= soft_polls
    hold_structure = bool(ctx.get("hold_structure_ok"))
    hold_rsi_ok = bool(ctx.get("hold_rsi_ok"))
    hold_bullish_ok = bool(ctx.get("hold_bullish_ok"))
    hold_rsi_cross = bool(ctx.get("hold_rsi_cross"))
    hold_ok = bool(ctx.get("entry_hold_ok")) or (
        hold_structure and hold_rsi_ok and hold_bullish_ok
    )
    hold_breakout_low = int(ctx.get("hold_breakout_low") or 0)

    body_pct = float(ctx.get("body_pct") or 0.0)
    range_ratio = float(ctx.get("range_ratio") or 0.0)
    body_ok = body_min <= 0 or body_pct >= body_min
    range_ok = range_min <= 0 or range_ratio >= range_min
    ma20_mode = str(
        ctx.get("ma20_mode")
        or getattr(settings, "breakout_ma20_mode", None)
        or "above"
    ).strip().lower()
    if ma20_mode not in ("above", "cross"):
        ma20_mode = "above"
    if "ma20_signal_ok" in ctx:
        ma20_signal_ok = bool(ctx.get("ma20_signal_ok"))
    elif ma20_mode == "cross":
        ma20_signal_ok = bool(ctx.get("ma20_cross_ok"))
    else:
        ma20_v = ctx.get("ma20")
        ma20_signal_ok = bool(
            ctx.get("ma20_above_ok")
            if "ma20_above_ok" in ctx
            else (ma20_v is not None and confirm_close > float(ma20_v))
        )
    grace_active = bool(ctx.get("ma20_grace_active"))
    grace_waiting = bool(ctx.get("ma20_grace_waiting"))
    grace_bars = int(ctx.get("ma20_grace_bars") or getattr(settings, "breakout_ma20_grace_bars", 3) or 3)
    ma20_ok = (not require_ma20) or ma20_signal_ok
    ctx["body_pct"] = body_pct
    ctx["body_min"] = body_min
    ctx["body_ok"] = body_ok
    ctx["range_ratio"] = range_ratio
    ctx["range_min"] = range_min
    ctx["range_ok"] = range_ok
    ctx["ma20_mode"] = ma20_mode
    ctx["ma20_signal_ok"] = ma20_signal_ok
    ctx["ma20_ok"] = ma20_ok
    ctx["require_ma20_cross"] = require_ma20
    ctx["ma20_grace_waiting"] = grace_waiting
    ctx["ma20_grace_bars"] = grace_bars
    ctx["ma20_grace_active"] = grace_active

    ctx["confirm_close"] = confirm_close
    ctx["confirm_high"] = confirm_high
    ctx["entry_soft_streak"] = soft_streak
    ctx["soft_bar_streak"] = soft_bar_streak
    ctx["entry_soft_polls"] = soft_polls
    ctx["entry_hard_ok"] = hard_ok
    ctx["entry_soft_ok"] = soft_ok
    ctx["entry_hold_ok"] = hold_ok
    ctx["hold_bullish_ok"] = hold_bullish_ok
    ctx["entry_hard_enabled"] = use_hard
    ctx["entry_soft_enabled"] = use_soft
    ctx["entry_hold_enabled"] = use_hold

    # 가격 하한: HOLD 구조 성립 시 돌파봉 저가, 그 외 레벨
    price_floor = level_price
    floor_label = "레벨"
    if use_hold and hold_structure and hold_breakout_low > 0:
        price_floor = hold_breakout_low
        floor_label = "돌파봉저가"
    price_ok = current_price > price_floor
    ctx["price_floor"] = price_floor
    ctx["price_floor_label"] = floor_label
    ctx["price_ok"] = price_ok

    max_change = float(getattr(settings, "breakout_max_change_pct", 12.0) or 12.0)
    overheat_ok = not (
        change_rate is not None and float(change_rate) >= max_change
    )
    ctx["overheat_ok"] = overheat_ok
    ctx["max_change_pct"] = max_change

    pullback_cap = _breakout_pullback_cap(settings)
    prev_close = _implied_prev_close(
        current_price, change_rate, ctx.get("prev_close"),
    )
    day_high = int(ctx.get("day_high") or 0)
    pullback_pp = None
    pullback_ok = True
    if pullback_cap > 0 and day_high > 0 and prev_close:
        from utils.market_risk_gate import pullback_from_high_pp
        pullback_pp = pullback_from_high_pp(day_high, current_price, prev_close)
        if pullback_pp is not None:
            pullback_ok = pullback_pp < pullback_cap
    ctx["prev_close"] = prev_close
    ctx["day_high"] = day_high or None
    ctx["pullback_pp"] = pullback_pp
    ctx["pullback_cap_pct"] = pullback_cap
    ctx["pullback_ok"] = pullback_ok

    day_volume = int(ctx.get("day_volume") or 0)
    prev_volume = int(ctx.get("prev_volume") or 0)
    vol_mult = float(getattr(settings, "breakout_vol_mult", 1.5) or 1.5)
    volume_ratio = (day_volume / prev_volume) if prev_volume > 0 else None
    if volume_ratio is not None:
        ctx["volume_ratio"] = volume_ratio
    volume_ok = bool(volume_ratio is not None and volume_ratio >= vol_mult)

    # MA20 유예창(대기·상회 후속봉 공통): 돌파봉 장대·거래량 상속
    # → 후속봉 거래량 부족으로 대기 전에 탈락하지 않도록
    if require_ma20 and grace_active:
        if not body_ok and ctx.get("ma20_grace_inherit_body_ok"):
            body_ok = True
            body_pct = float(ctx.get("ma20_grace_breakout_body_pct") or body_pct)
            ctx["body_ok"] = body_ok
            ctx["body_pct"] = body_pct
        if not volume_ok and ctx.get("ma20_grace_inherit_volume_ok"):
            brk_day = int(ctx.get("ma20_grace_breakout_day_volume") or 0)
            brk_prev = int(ctx.get("ma20_grace_breakout_prev_volume") or 0)
            if brk_prev > 0:
                day_volume = brk_day
                prev_volume = brk_prev
                volume_ratio = brk_day / brk_prev
                ctx["volume_ratio"] = volume_ratio
                ctx["day_volume"] = day_volume
                ctx["prev_volume"] = prev_volume
                volume_ok = bool(volume_ratio >= vol_mult)

    ctx["volume_ok"] = volume_ok
    ctx["vol_mult"] = vol_mult

    entry_any_ok = False
    if use_hard or use_soft or use_hold:
        entry_any_ok = (
            (use_hard and hard_ok)
            or (use_soft and soft_ok)
            or (use_hold and hold_ok)
        )
    else:
        entry_any_ok = True  # TOUCH
    ctx["entry_any_ok"] = entry_any_ok

    checks = _breakout_gate_checks(
        current_price=current_price,
        change_rate=change_rate,
        level_price=level_price,
        level_kind=level_kind,
        price_ok=price_ok,
        price_floor=price_floor,
        floor_label=floor_label,
        volume_ok=volume_ok,
        volume_ratio=volume_ratio,
        vol_mult=vol_mult,
        overheat_ok=overheat_ok,
        max_change=max_change,
        use_hard=use_hard,
        hard_ok=hard_ok,
        confirm_close=confirm_close,
        confirm_high=int(ctx.get("confirm_high") or 0),
        use_soft=use_soft,
        soft_ok=soft_ok,
        soft_streak=soft_streak,
        soft_bar_streak=soft_bar_streak,
        soft_polls=soft_polls,
        use_hold=use_hold,
        hold_ok=hold_ok,
        hold_structure=hold_structure,
        hold_rsi_cross=hold_rsi_cross,
        hold_rsi_ok=hold_rsi_ok,
        hold_bullish_ok=hold_bullish_ok,
        hold_armed=bool(ctx.get("hold_armed")),
        hold_breakout_low=hold_breakout_low,
        hold_rsi=ctx.get("hold_rsi"),
        hold_rsi_prev=ctx.get("hold_rsi_prev"),
        hold_rsi_before_prev=ctx.get("hold_rsi_before_prev"),
        hold_wait_reason=str(ctx.get("hold_wait_reason") or ""),
        hold_rsi_min=float(
            ctx.get("hold_rsi_min")
            if ctx.get("hold_rsi_min") is not None
            else getattr(settings, "breakout_hold_rsi_min", 30) or 30
        ),
        entry_any_ok=entry_any_ok,
        ma20_ok=ma20_ok,
        require_ma20=require_ma20,
        ma20=ctx.get("ma20"),
        ma20_detail=str(ctx.get("ma20_grace_reason") or ""),
        body_ok=body_ok,
        body_pct=body_pct,
        body_min=body_min,
        range_ok=range_ok,
        range_ratio=range_ratio,
        range_min=range_min,
        pullback_ok=pullback_ok,
        pullback_pp=pullback_pp,
        pullback_cap=pullback_cap,
        day_high=day_high,
    )
    ctx["gate_checks"] = checks

    if not price_ok:
        proximity = (current_price / price_floor - 1) * 100
        extra = ""
        if use_hold and ctx.get("hold_wait_reason"):
            extra = f" · {ctx.get('hold_wait_reason')}"
        elif use_hold and ctx.get("hold_armed"):
            extra = " · HOLD armed(다음봉 대기)"
        return False, (
            f"돌파 전 ({current_price:,} ≤ {price_floor:,} {floor_label}, "
            f"{proximity:+.2f}%){extra}"
        )

    if change_rate is not None and float(change_rate) >= max_change:
        return False, f"과열 컷 ({float(change_rate):.2f}% ≥ {max_change:g}%)"

    if not pullback_ok and pullback_pp is not None:
        return False, (
            f"고점대비 눌림 과다 ({pullback_pp:.2f}%p ≥ {pullback_cap:g}%p)"
        )

    if prev_volume <= 0:
        return False, "비교 거래량 없음(분봉)"
    if not volume_ok:
        return False, f"거래량 부족 ({volume_ratio:.2f}배 < {vol_mult:g}배)"

    if require_ma20 and not ma20_ok:
        if grace_waiting:
            return False, str(ctx.get("ma20_grace_reason") or f"MA20 유예 대기 (/{grace_bars}봉)")
        ma20_v = ctx.get("ma20")
        ma_bit = f" MA20={ma20_v:,.0f}" if ma20_v else ""
        label = "MA20 상향 돌파 아님" if ma20_mode == "cross" else "MA20 상회 아님"
        expired = str(ctx.get("ma20_grace_reason") or "")
        if ctx.get("ma20_grace_expired") and expired:
            return False, f"{label} · {expired} (종가 {confirm_close:,}{ma_bit})"
        return False, f"{label} (종가 {confirm_close:,}{ma_bit})"
    if body_min > 0 and not body_ok:
        return False, f"장대 부족 (몸통 {body_pct:.2f}% < {body_min:g}%)"
    if range_min > 0 and not range_ok:
        return False, f"범위 확장 부족 ({range_ratio:.2f}× < {range_min:g}×)"

    # 진입 확인 HARD / SOFT / HOLD
    if use_hard or use_soft or use_hold:
        passed_modes: List[str] = []
        if use_hard and hard_ok:
            passed_modes.append("HARD")
        if use_soft and soft_ok:
            if soft_bar_streak >= soft_polls:
                passed_modes.append(f"SOFT 봉{soft_bar_streak}/{soft_polls}")
            else:
                passed_modes.append(f"SOFT {soft_streak}/{soft_polls}")
        if use_hold and hold_ok:
            rsi_v = ctx.get("hold_rsi")
            rsi_bit = f" RSI{rsi_v}" if rsi_v is not None else ""
            passed_modes.append(f"HOLD{rsi_bit}+양봉")
        if not passed_modes:
            wait_parts: List[str] = []
            if use_hard:
                if confirm_close > 0 or confirm_high > 0:
                    wait_parts.append(
                        f"HARD 미충족(직전고가 {confirm_high:,}/종가 {confirm_close:,} "
                        f"≤ 레벨 {level_price:,})"
                    )
                else:
                    wait_parts.append("HARD 미충족(직전봉 없음)")
            if use_soft:
                wait_parts.append(
                    f"SOFT 스캔 {soft_streak}/{soft_polls}"
                    f"·봉 {soft_bar_streak}/{soft_polls}"
                )
            if use_hold:
                wait_parts.append(
                    str(ctx.get("hold_wait_reason") or "HOLD 미충족")
                )
            return False, f"진입 확인 대기 ({', '.join(wait_parts)})"
        mode_label = "+".join(passed_modes)
        ctx["entry_confirm_mode"] = mode_label
        quality = []
        if require_ma20:
            quality.append("MA20↑")
        if body_min > 0:
            quality.append(f"장대{body_pct:.1f}%")
        if range_min > 0:
            quality.append(f"범위{range_ratio:.1f}×")
        qbit = (" · " + "+".join(quality)) if quality else ""
        ok_reason = (
            f"돌파 통과 ({mode_label} · {level_kind} {level_price:,}, "
            f"거래량 {volume_ratio:.2f}배{qbit})"
        )
        return _breakout_apply_program_gate(settings, ctx, True, ok_reason)

    ctx["entry_confirm_mode"] = "TOUCH"
    return _breakout_apply_program_gate(
        settings,
        ctx,
        True,
        f"돌파 통과 (TOUCH · {level_kind} {level_price:,}, 거래량 {volume_ratio:.2f}배)",
    )


def _breakout_apply_program_gate(
    settings: AutoTradeSettings,
    ctx: Dict[str, Any],
    ok: bool,
    reason: str,
) -> Tuple[bool, str]:
    """5분 게이트 통과 후에만 프로그램 순매수(이미 조회된 ctx)를 AND."""
    if not ok:
        return False, reason
    require = bool(getattr(settings, "breakout_require_program_net", False))
    if not require:
        return True, reason
    if not ctx.get("program_net_checked"):
        return True, reason
    prog_ok = bool(ctx.get("program_net_ok"))
    prog_reason = str(ctx.get("program_net_reason") or "")
    n = int(ctx.get("program_lookback") or PROGRAM_LOOKBACK_DEFAULT)
    m = int(ctx.get("program_min_buy") or PROGRAM_MIN_BUY_DEFAULT)
    buy_n = ctx.get("program_buy_count")
    detail = prog_reason or (
        f"프로그램 순매수 {buy_n}/{n}칸 (필요 {m})"
        if buy_n is not None
        else "프로그램 수급"
    )
    checks = list(ctx.get("gate_checks") or [])
    checks.append(_gate_check("프로그램순매수", prog_ok, detail, enabled=True))
    ctx["gate_checks"] = checks
    if not prog_ok:
        return False, prog_reason or "프로그램 매수세 부족"
    return True, f"{reason} · {detail}"


def _gate_check(
    key: str,
    ok: bool,
    detail: str = "",
    *,
    enabled: bool = True,
) -> Dict[str, Any]:
    return {
        "key": key,
        "ok": bool(ok),
        "detail": detail or "",
        "enabled": bool(enabled),
    }


def _breakout_gate_checks(
    *,
    current_price: int,
    change_rate: Optional[float],
    level_price: int,
    level_kind: str,
    price_ok: bool,
    price_floor: int,
    floor_label: str,
    volume_ok: bool,
    volume_ratio: Optional[float],
    vol_mult: float,
    overheat_ok: bool,
    max_change: float,
    use_hard: bool,
    hard_ok: bool,
    confirm_close: int,
    confirm_high: int,
    use_soft: bool,
    soft_ok: bool,
    soft_streak: int,
    soft_bar_streak: int,
    soft_polls: int,
    use_hold: bool,
    hold_ok: bool,
    hold_structure: bool,
    hold_rsi_cross: bool,
    hold_rsi_ok: bool,
    hold_bullish_ok: bool,
    hold_armed: bool,
    hold_breakout_low: int,
    hold_rsi: Any,
    hold_rsi_prev: Any,
    hold_rsi_before_prev: Any,
    hold_wait_reason: str,
    hold_rsi_min: float,
    entry_any_ok: bool,
    ma20_ok: bool = True,
    require_ma20: bool = False,
    ma20: Any = None,
    ma20_detail: str = "",
    body_ok: bool = True,
    body_pct: float = 0.0,
    body_min: float = 0.0,
    range_ok: bool = True,
    range_ratio: float = 0.0,
    range_min: float = 0.0,
    pullback_ok: bool = True,
    pullback_pp: Optional[float] = None,
    pullback_cap: float = 0.0,
    day_high: int = 0,
) -> List[Dict[str, Any]]:
    """돌파 후보 UI용 조건별 체크리스트."""
    checks: List[Dict[str, Any]] = []
    price_detail = (
        f"{current_price:,} > {price_floor:,} ({floor_label})"
        if price_ok
        else f"{current_price:,} ≤ {price_floor:,} ({floor_label})"
    )
    checks.append(_gate_check("가격", price_ok, price_detail))

    if volume_ratio is None:
        vol_detail = "비교 거래량 없음"
    else:
        vol_detail = f"{volume_ratio:.2f}배 / ≥{vol_mult:g}배"
    checks.append(_gate_check("거래량", volume_ok, vol_detail))

    if require_ma20:
        if ma20_detail:
            detail = ma20_detail
        elif ma20 is not None:
            detail = (
                f"종가 상향돌파 MA20={float(ma20):,.0f}"
                if ma20_ok
                else f"미돌파 MA20={float(ma20):,.0f}"
            )
        else:
            detail = "MA20 계산 불가" if not ma20_ok else "OK"
        checks.append(_gate_check("MA20상향", ma20_ok, detail, enabled=True))
    if body_min > 0:
        checks.append(_gate_check(
            "장대", body_ok, f"몸통 {body_pct:.2f}% / ≥{body_min:g}%", enabled=True,
        ))
    if range_min > 0:
        checks.append(_gate_check(
            "범위확장", range_ok, f"{range_ratio:.2f}× / ≥{range_min:g}×", enabled=True,
        ))

    if change_rate is None:
        oh_detail = f"등락 없음 · 컷 {max_change:g}%"
    else:
        oh_detail = f"{float(change_rate):+.2f}% / <{max_change:g}%"
    checks.append(_gate_check("과열", overheat_ok, oh_detail))

    if pullback_cap > 0:
        if pullback_pp is None:
            pb_detail = "고점/전일종가 없음"
        else:
            pb_detail = f"{pullback_pp:.2f}%p / <{pullback_cap:g}%p"
            if day_high:
                pb_detail += f" (고가 {day_high:,})"
        checks.append(_gate_check("고점눌림", pullback_ok, pb_detail, enabled=True))

    if use_hard:
        if hard_ok:
            if confirm_close > level_price:
                hard_detail = f"종가 {confirm_close:,} > 레벨 {level_price:,}"
            else:
                hard_detail = f"고가 {confirm_high:,} > 레벨 {level_price:,}"
        elif confirm_close > 0 or confirm_high > 0:
            hard_detail = (
                f"고가 {confirm_high:,}/종가 {confirm_close:,} ≤ 레벨 {level_price:,}"
            )
        else:
            hard_detail = "직전봉 없음"
        checks.append(_gate_check("HARD", hard_ok, hard_detail, enabled=True))
    else:
        checks.append(_gate_check("HARD", False, "OFF", enabled=False))

    if use_soft:
        soft_detail = (
            f"스캔 {soft_streak}/{soft_polls} · 봉 {soft_bar_streak}/{soft_polls}"
        )
        checks.append(_gate_check("SOFT", soft_ok, soft_detail, enabled=True))
    else:
        checks.append(_gate_check("SOFT", False, "OFF", enabled=False))

    if use_hold:
        struct_detail = (
            f"저가유지 · 돌파저가 {hold_breakout_low:,}"
            if hold_structure and hold_breakout_low
            else ("armed(다음봉 대기)" if hold_armed else (hold_wait_reason or "구조 미충족"))
        )
        checks.append(_gate_check("HOLD구조", hold_structure, struct_detail, enabled=True))

        if hold_rsi_before_prev is not None and hold_rsi_prev is not None:
            cross_detail = f"{float(hold_rsi_before_prev):.1f}→{float(hold_rsi_prev):.1f}"
        elif hold_rsi_prev is not None:
            cross_detail = f"전봉 RSI {float(hold_rsi_prev):.1f}"
        else:
            cross_detail = hold_wait_reason or "전봉 교차 대기"
        checks.append(_gate_check("전봉RSI교차", hold_rsi_cross, cross_detail, enabled=True))

        rsi_held = bool(hold_rsi is not None and float(hold_rsi) > float(hold_rsi_min))
        rsi_now_detail = (
            f"현재 RSI {float(hold_rsi):.1f} / >{hold_rsi_min:g}"
            if hold_rsi is not None
            else f"RSI 없음 · >{hold_rsi_min:g}"
        )
        checks.append(_gate_check("RSI유지", rsi_held, rsi_now_detail, enabled=True))
        checks.append(_gate_check(
            "현재양봉",
            hold_bullish_ok,
            "양봉" if hold_bullish_ok else "양봉 아님",
            enabled=True,
        ))
        checks.append(_gate_check(
            "HOLD",
            hold_ok,
            "통과" if hold_ok else (hold_wait_reason or "미충족"),
            enabled=True,
        ))
    else:
        checks.append(_gate_check("HOLD", False, "OFF", enabled=False))

    checks.append(_gate_check(
        "진입확인",
        entry_any_ok,
        "HARD∨SOFT∨HOLD" if (use_hard or use_soft or use_hold) else "TOUCH",
    ))
    return checks


def resolve_breakout_level_from_minute_bars(
    bars: List[Dict[str, Any]],
    settings: AutoTradeSettings,
    *,
    exclude_forming: bool = True,
) -> Tuple[Optional[Dict[str, Any]], str]:
    """5분봉 기준 돌파 레벨·거래량·MA20 컨텍스트.

    - exclude_forming=True(실매매): 최신봉은 형성 중 → 직전 완성봉이 확인봉
    - exclude_forming=False(히스토리 시뮬): 마지막 봉을 완성 확인봉으로 사용
    - 돌파 레벨은 확인봉을 제외한 이전 완성봉으로 계산
    - 거래량: 확인봉 ÷ 직전 N봉 평균
    - MA20 상향: 직전봉 종가≤직전 MA20 이고 확인봉 종가>MA20 (전일 분봉 포함 SMA)
    """
    if not bars:
        return None, "5분봉 데이터 없음(돌파)"
    rows = sorted(bars, key=lambda row: str(row.get("timestamp", "")))
    if len(rows) < 3:
        return None, "5분봉 부족(돌파)"

    if exclude_forming:
        completed = rows[:-1]
    else:
        completed = rows
    if len(completed) < 2:
        return None, "5분봉 부족(돌파)"
    confirm = completed[-1]
    prior_for_level = completed[:-1]
    if not prior_for_level:
        return None, "5분봉 부족(돌파 레벨)"

    mode = str(getattr(settings, "breakout_level_mode", "prev_high") or "prev_high")
    n_bar = max(1, int(getattr(settings, "breakout_n_day", 10) or 10))

    if mode in ("n_day_high", "n_bar_high"):
        mode = "n_day_high"
        window = prior_for_level[-n_bar:]
        if len(window) < n_bar:
            return None, f"N봉 고가 데이터 부족 ({len(window)}/{n_bar})"
        level = max(int(row.get("high") or 0) for row in window)
    else:
        mode = "prev_high"
        level = int(prior_for_level[-1].get("high") or 0)

    if level <= 0:
        return None, "돌파 레벨 계산 불가"

    confirm_open = int(confirm.get("open") or 0)
    confirm_close = int(confirm.get("close") or 0)
    confirm_high = int(confirm.get("high") or 0)
    confirm_low = int(confirm.get("low") or 0)

    soft_bar_streak = 0
    for row in reversed(completed):
        c = int(row.get("close") or 0)
        h = int(row.get("high") or 0)
        if c > level or h > level:
            soft_bar_streak += 1
        else:
            break

    vol_window = prior_for_level[-n_bar:] if prior_for_level else []
    avg_prev = 0.0
    if vol_window:
        vols = [int(row.get("volume") or 0) for row in vol_window]
        positive = [v for v in vols if v > 0]
        if not positive and len(prior_for_level) > len(vol_window):
            # N창이 전부 0이면 확인봉 이전 전체에서 양성 거래량 평균 (장초·데이터 공백 완화)
            vols_all = [int(row.get("volume") or 0) for row in prior_for_level]
            positive = [v for v in vols_all if v > 0]
        if positive:
            avg_prev = sum(positive) / len(positive)

    body_pct = 0.0
    if confirm_open > 0 and confirm_close > 0:
        body_pct = (confirm_close / confirm_open - 1.0) * 100.0

    range_lookback = min(12, len(prior_for_level))
    avg_range = 0.0
    range_ratio = 0.0
    if range_lookback > 0:
        ranges = [
            max(0, int(r.get("high") or 0) - int(r.get("low") or 0))
            for r in prior_for_level[-range_lookback:]
        ]
        positive_r = [x for x in ranges if x > 0]
        if positive_r:
            avg_range = sum(positive_r) / len(positive_r)
            bar_range = max(0, confirm_high - confirm_low)
            if avg_range > 0:
                range_ratio = bar_range / avg_range

    closes = [float(r.get("close") or 0) for r in completed]
    ma20 = None
    ma20_prev = None
    ma20_cross_ok = False
    ma20_above_ok = False
    if len(closes) >= 20:
        ma20 = sum(closes[-20:]) / 20.0
        ma20_above_ok = bool(confirm_close > ma20)
        if len(closes) >= 21:
            ma20_prev = sum(closes[-21:-1]) / 20.0
            prev_close = closes[-2]
            # クラシック 상향 + 당봉 시가 이하에서 종가 돌파 + 저가 터치 후 종가 상회
            classic = (
                prev_close > 0
                and ma20_prev is not None
                and prev_close <= ma20_prev
                and confirm_close > ma20
            )
            intrabar = bool(confirm_open > 0 and confirm_open <= ma20 < confirm_close)
            reclaim = bool(
                confirm_low > 0
                and ma20 is not None
                and confirm_low <= ma20 * 1.002
                and confirm_close > ma20
                and confirm_close > confirm_open
            )
            ma20_cross_ok = bool(classic or intrabar or reclaim)

    # above=종가>MA20 / cross=상향돌파(기본 above — 갭장·HTS이평 차이 완화)
    ma20_mode = str(getattr(settings, "breakout_ma20_mode", None) or "above").strip().lower()
    if ma20_mode not in ("above", "cross"):
        ma20_mode = "above"
    ma20_signal_ok = ma20_cross_ok if ma20_mode == "cross" else ma20_above_ok

    return {
        "level_kind": mode,
        "level_price": level,
        "confirm_open": confirm_open,
        "confirm_close": confirm_close,
        "confirm_high": confirm_high,
        "confirm_low": confirm_low,
        "soft_bar_streak": soft_bar_streak,
        "day_volume": int(confirm.get("volume") or 0),
        "prev_volume": int(round(avg_prev)) if avg_prev > 0 else 0,
        "bar_interval": BREAKOUT_BAR_INTERVAL,
        "n_bar": n_bar,
        "body_pct": body_pct,
        "range_ratio": range_ratio,
        "avg_range": avg_range,
        "ma20": ma20,
        "ma20_prev": ma20_prev,
        "ma20_cross_ok": ma20_cross_ok,
        "ma20_above_ok": ma20_above_ok,
        "ma20_mode": ma20_mode,
        "ma20_signal_ok": ma20_signal_ok,
        "breakout_bar_low": confirm_low,
    }, ""
