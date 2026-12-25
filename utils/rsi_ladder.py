"""RSI 저점 매수사다리(-5%) — 순수 계산 + JSON 상태 저장소.

docs/PRD_RSI_LADDER.md 기준.
- 1차 진입: (주봉 RSI 저점 OR 일봉 RSI 저점 에피소드 N회) AND 20/60 GC
  또는 가격 도달 모드(현재가 ≤ 매수 목표가, 장중 10분 감시)
- 추가 매수: 장중 10분마다 현재가 ≤ 직전 체결가 × (1 - step%) 호가 내림, 하루 1단계, max_steps 까지
  (즉시 매수는 시장가, 확인 매수는 상한 이내 지정가 FOK)
- 매도: 무장 전에는 매도 없음. 무장(peak ≥ +15%) 후 S1 MA10 50% / S2 MA15 25% / S3 MA20 잔량
  익절은 알림 후 3분 유예(취소 없으면 매도)
"""
from __future__ import annotations

import json
import hashlib
import inspect
import logging
import os
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence

from utils.ladder_collapse import collapse_active, collapse_reason
from utils.ladder_confirmation import check_confirmation, step_rule
from utils.rwm_bowl import (
    is_week_closed,
    resample_weekly,
    sma_series,
    wilder_rsi_series,
)

STRATEGY_KEY = "rsi_ladder"
STRATEGY_LABEL = "매수사다리"

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_STATE_PATH = _PROJECT_ROOT / "logs" / "_rsi_ladder_state.json"
_AUDIT_LOG_PATH = _PROJECT_ROOT / "logs" / "_rsi_ladder_audit.jsonl"
logger = logging.getLogger(__name__)

PLAN_STATUSES = ("RSI_WAIT", "ACTIVE", "FULL", "EXITING", "PAUSED", "DONE")
OPEN_STATUSES = ("RSI_WAIT", "ACTIVE", "FULL", "EXITING", "PAUSED")

DEFAULT_PROFILE: Dict[str, Any] = {
    "entry_mode": "auto",          # auto | manual | price
    "entry_price": 0,              # price 모드: 현재가 ≤ 이 가격이면 1차 매수
    "rsi_period": 14,
    "rsi_weekly_th": 30.0,
    "rsi_daily_th": 30.0,
    "rsi_reset": 35.0,             # 일봉 저점 에피소드 종료 기준
    "weekly_lookback_weeks": 26,
    "daily_lookback": 120,
    "daily_low_count": 3,
    "gc_fresh_days": 3,
    "gc_near_pct": 2.0,
    "step_pct": 5.0,
    "add_rules": None,             # 2차부터 적용할 확인 조건. 기존 계획은 가격 도달 즉시.
    "max_steps": 10,
    # equal=균등 / grow=아래로 많이(피라미드) / shrink=위에 많이(역피라미드)
    "alloc_mode": "equal",
    "alloc_ratio": 1.2,
    "first_boost": False,         # True면 1차가 총액의 first_boost_pct%
    "first_boost_pct": 20.0,
    "s0_enabled": False,
    "s0_profit_only": True,
    "tp_arm_pct": 15.0,
    "s1_ratio": 0.5,
    "s2_ratio": 0.25,
}

SELL_RULE_LABEL = {
    "S0": "MA20 이탈 50%",
    "S1": "익절 MA10 이탈 50%",
    "S2": "익절 MA15 이탈 25%",
    "S3": "익절 MA20 이탈 잔량",
    "MANUAL_HALF": "수동 50% 매도",
    "MANUAL_ALL": "수동 전량 매도",
}

SELL_REASON_CODE = {
    "S0": "LADDER_S0",
    "S1": "LADDER_S1",
    "S2": "LADDER_S2",
    "S3": "LADDER_S3",
    "MANUAL_HALF": "LADDER_MANUAL",
    "MANUAL_ALL": "LADDER_MANUAL",
}

TAKE_PROFIT_RULES = ("S1", "S2", "S3")
SELL_CONFIRM_SEC = 180

SELL_LADDER_MAS = (5, 10, 15, 20, 60, 120)
SELL_LADDER_MAX_LEVELS = 10


# ───────────────────────── 기본 계산 ─────────────────────────

def tick_size(price: float) -> int:
    p = float(price)
    if p < 2000:
        return 1
    if p < 5000:
        return 5
    if p < 20000:
        return 10
    if p < 50000:
        return 50
    if p < 200000:
        return 100
    if p < 500000:
        return 500
    return 1000


def tick_floor(price: float) -> int:
    """호가 단위 내림. 경계 가격대의 단위 변화도 처리."""
    p = float(price)
    if p <= 0:
        return 0
    t = tick_size(p)
    v = int(p // t) * t
    # 내림 결과가 더 작은 단위 구간으로 떨어진 경우 그 구간 단위로 다시 맞춤
    t2 = tick_size(v)
    if t2 != t:
        v = int(p // t2) * t2
    return int(v)


def is_ladder_rule(rule: str) -> bool:
    return str(rule or "").startswith("L") and ":" in str(rule)


def is_stop_loss_rule(rule: str) -> bool:
    return str(rule or "").startswith("SL:P")


def _is_grace_rule(rule: str) -> bool:
    return rule in TAKE_PROFIT_RULES or is_ladder_rule(rule)


def is_take_profit(rules: Sequence[str]) -> bool:
    return any(_is_grace_rule(r) for r in (rules or []))


def sell_rule_label(rule: str) -> str:
    """S0~S3·수동은 고정 라벨, 매도사다리 규칙(L1:P12000 / L2:M20-1.5 / L3:P11000v / L4:M20^)은 코드에서 라벨을 만든다.

    접미사 없음·P = 도달, P…v = 가격 이탈, M = 이평 이탈, M…^ = 이평 도달.
    """
    r = str(rule or "")
    if r in SELL_RULE_LABEL:
        return SELL_RULE_LABEL[r]
    if r.startswith("SL:P"):
        try:
            return f"손절가 {int(float(r[4:])):,}원 이탈"
        except ValueError:
            return r
    if not is_ladder_rule(r):
        return r
    head, body = r.split(":", 1)
    step = head[1:]
    if body.startswith("P"):
        break_side = body.endswith("v")
        num = body[1:-1] if break_side else body[1:]
        try:
            return f"매도사다리 {step}차 {int(float(num)):,}원 {'이탈' if break_side else '도달'}"
        except ValueError:
            return r
    if body.startswith("M"):
        reach = body.endswith("^")
        core = body[1:-1] if reach else body[1:]
        ma, off = core, ""
        for i, ch in enumerate(core):
            if ch in "+-":
                ma, off = core[:i], core[i:]
                break
        suffix = f" {off}%" if off else ""
        return f"매도사다리 {step}차 MA{ma}{suffix} {'도달' if reach else '이탈'}"
    return r


def sell_reason_code(rule: str) -> str:
    if str(rule or "").startswith("SL:P"):
        return "LADDER_STOP_LOSS"
    if is_ladder_rule(rule):
        return "LADDER_SELL"
    return SELL_REASON_CODE.get(rule, "LADDER_MANUAL")


def sell_hold_ready(pending: Optional[Dict[str, Any]], now: datetime) -> bool:
    """익절 유예(HOLD)가 끝났으면 True. 시각을 못 읽으면 바로 진행한다."""
    if not pending or pending.get("status") != "HOLD":
        return False
    raw = pending.get("execute_at")
    if not raw:
        return True
    try:
        from utils.datetime_kst import as_kst

        return as_kst(now) >= as_kst(datetime.fromisoformat(str(raw)))
    except (TypeError, ValueError):
        return True


def release_sell_hold(plan: Dict[str, Any], now: datetime) -> bool:
    """유예가 끝난 익절을 주문 대기(QUEUED)로 넘긴다."""
    pending = plan.get("pending_sell") or {}
    if not sell_hold_ready(pending, now):
        return False
    pending["status"] = "QUEUED"
    return True


def confirm_sell_hold(plan: Dict[str, Any]) -> bool:
    """유예 중 바로 익절."""
    pending = plan.get("pending_sell") or {}
    if pending.get("status") != "HOLD":
        return False
    pending["status"] = "QUEUED"
    return True


def cancel_sell_hold(plan: Dict[str, Any]) -> bool:
    """유예 중 이번 익절 취소. 같은 규칙은 다음 판정에서 다시 볼 수 있게 플래그를 되돌린다."""
    pending = plan.get("pending_sell") or {}
    if pending.get("status") != "HOLD":
        return False
    flags = plan.setdefault("sell_flags", {})
    for rule in pending.get("rules") or []:
        if _is_grace_rule(rule):
            flags.pop(rule, None)
    prev = pending.get("status_before")
    if plan.get("status") == "EXITING" and prev in PLAN_STATUSES:
        plan["status"] = prev
    plan["pending_sell"] = None
    return True


def merge_profile(overrides: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    p = dict(DEFAULT_PROFILE)
    for k, v in (overrides or {}).items():
        if k in DEFAULT_PROFILE and v is not None:
            base = DEFAULT_PROFILE[k]
            try:
                if isinstance(base, bool):
                    p[k] = bool(v)
                elif isinstance(base, int):
                    p[k] = int(v)
                elif isinstance(base, float):
                    p[k] = float(v)
                else:
                    p[k] = v
            except (TypeError, ValueError):
                pass
    p["max_steps"] = max(1, min(20, int(p["max_steps"])))
    p["step_pct"] = max(0.5, min(50.0, float(p["step_pct"])))
    p["alloc_ratio"] = round(max(1.05, min(3.0, float(p["alloc_ratio"]))), 2)
    p["first_boost_pct"] = round(max(5.0, min(80.0, float(p["first_boost_pct"]))), 1)
    if p["alloc_mode"] not in ("equal", "grow", "shrink"):
        p["alloc_mode"] = "equal"
    if p["entry_mode"] not in ("auto", "manual", "price"):
        p["entry_mode"] = "auto"
    p["entry_price"] = max(0, int(p["entry_price"]))
    return p


def step_amounts(budget: int, steps: int, mode: str = "equal", ratio: float = 1.2,
                 first_boost: bool = False, first_boost_pct: float = 20.0) -> List[int]:
    """차수별 예산. 균등은 총액//차수, grow/shrink는 직전 대비 ratio배(합 = 총액).

    grow: 차수가 오를수록 커짐(피라미드). shrink: 차수가 오를수록 작아짐(역피라미드).
    first_boost면 1차가 총액의 first_boost_pct%이고, 나머지를 같은 방식으로 나눈다.
    """
    n = max(1, int(steps))
    budget = max(0, int(budget))
    if first_boost and n > 1 and budget > 0:
        pct = max(5.0, min(80.0, float(first_boost_pct)))
        first = int(budget * pct / 100.0)
        tail = step_amounts(budget - first, n - 1, mode, ratio)
        return [first] + tail
    return _split_amounts(budget, n, mode, ratio)


def _split_amounts(budget: int, steps: int, mode: str, ratio: float) -> List[int]:
    n = max(1, int(steps))
    budget = max(0, int(budget))
    r = float(ratio)
    geometric = mode in ("grow", "shrink") and r > 1.0 and n > 1
    if not geometric:
        return [budget // n] * n
    if mode == "shrink":
        weights = [r ** (n - 1 - i) for i in range(n)]
    else:
        weights = [r ** i for i in range(n)]
    total_w = sum(weights)
    out = [int(budget * w / total_w) for w in weights]
    out[-1] += budget - sum(out)
    return out


def plan_step_amounts(plan: Dict[str, Any]) -> List[int]:
    prof = merge_profile(plan.get("profile") or {})
    if "step_budgets" in plan:
        amounts = plan["step_budgets"]
        if not isinstance(amounts, list) or len(amounts) != prof["max_steps"]:
            return [0] * prof["max_steps"]
        return list(amounts)
    return step_amounts(
        int(plan.get("budget") or 0), int(prof["max_steps"]), prof["alloc_mode"], prof["alloc_ratio"],
        bool(prof["first_boost"]), float(prof["first_boost_pct"]),
    )


def step_budget(plan: Dict[str, Any], step: int = 1) -> int:
    amounts = plan_step_amounts(plan)
    if int(step) <= 0:
        return amounts[-1]
    idx = max(0, min(int(step) - 1, len(amounts) - 1))
    return amounts[idx]


def step_qty(plan: Dict[str, Any], price: float, step: int = 1) -> int:
    if not price or price <= 0:
        return 0
    return int(step_budget(plan, step) // float(price))


def next_trigger(last_fill_price: float, step_pct: float) -> int:
    return tick_floor(float(last_fill_price) * (1.0 - float(step_pct) / 100.0))


def confirmation_cap(trigger: int, rule: dict) -> int:
    return tick_floor(trigger * (10000 + round(rule["cap_pct"] * 100)) // 10000)


def plan_step_gaps(plan: Dict[str, Any]) -> List[float]:
    """2차부터 순서대로, 각 차수 직전의 실제 체결가 대비 하락률."""
    prof = merge_profile(plan.get("profile"))
    return list(plan.get("step_gaps", [prof["step_pct"]] * (prof["max_steps"] - 1)))


def plan_trigger(plan: Dict[str, Any]) -> Optional[int]:
    filled = len(auto_fills(plan))
    last = last_fill_price(plan)
    gaps = plan_step_gaps(plan)
    if not last or not 1 <= filled <= len(gaps):
        return None
    return next_trigger(last, gaps[filled - 1])


def ladder_preview(base_price: float, budget: int, step_pct: float, max_steps: int,
                   alloc_mode: str = "equal", alloc_ratio: float = 1.2,
                   first_boost: bool = False, first_boost_pct: float = 20.0) -> List[Dict[str, Any]]:
    """기준가에서 매 단계 -step% 가정한 예상 사다리 (UI 미리보기)."""
    out: List[Dict[str, Any]] = []
    amounts = step_amounts(budget, max_steps, alloc_mode, alloc_ratio, first_boost, first_boost_pct)
    px = tick_floor(base_price)
    cum_qty = 0
    cum_amt = 0
    for i in range(1, max_steps + 1):
        if i > 1:
            px = next_trigger(px, step_pct)
        per = amounts[i - 1]
        qty = int(per // px) if px > 0 else 0
        cum_qty += qty
        cum_amt += qty * px
        out.append({
            "step": i,
            "price": px,
            "qty": qty,
            "amount": qty * px,
            "cum_qty": cum_qty,
            "cum_amount": cum_amt,
            "avg": round(cum_amt / cum_qty) if cum_qty else 0,
            "drop_pct": round((px / base_price - 1) * 100, 2) if base_price else 0,
        })
    return out


# ───────────────────────── 일봉 구성 ─────────────────────────

def bars_with_today(bars: Sequence[Dict[str, Any]], today: date, price: Optional[float]) -> List[Dict[str, Any]]:
    """확정 일봉 + 당일 임시봉(종가=현재가). 당일 봉이 이미 있으면 종가만 교체."""
    out = [dict(b) for b in bars if b["date"] < today]
    if price and price > 0:
        out.append({"date": today, "open": float(price), "high": float(price), "low": float(price),
                    "close": float(price), "volume": 0.0})
    return out


# ───────────────────────── 진입 판정 ─────────────────────────

def count_low_episodes(rsi: Sequence[Optional[float]], lookback: int, th: float, reset: float) -> Dict[str, Any]:
    """최근 lookback 봉에서 RSI ≤ th 저점 에피소드 수. RSI > reset 회복 시 에피소드 종료."""
    n = len(rsi)
    start = max(0, n - int(lookback))
    episodes: List[Dict[str, Any]] = []
    in_low = False
    for i in range(start, n):
        v = rsi[i]
        if v is None:
            continue
        if not in_low and v <= th:
            in_low = True
            episodes.append({"idx": i, "min": v})
        elif in_low:
            if v < episodes[-1]["min"]:
                episodes[-1]["min"] = v
            if v > reset:
                in_low = False
    return {"count": len(episodes), "episodes": episodes, "in_low": in_low}


def gc_state(closes: Sequence[float], fresh_days: int, near_pct: float) -> Dict[str, Any]:
    """20/60 SMA 골든크로스 상태. today | recent | above | near | none | na."""
    ma20 = sma_series(closes, 20)
    ma60 = sma_series(closes, 60)
    n = len(closes)
    if n < 61 or ma20[-1] is None or ma60[-1] is None:
        return {"state": "na", "ma20": ma20[-1] if n else None, "ma60": ma60[-1] if n else None, "gap_pct": None}
    a, b = float(ma20[-1]), float(ma60[-1])
    gap = (a / b - 1.0) * 100.0 if b else 0.0
    res = {"state": "none", "ma20": a, "ma60": b, "gap_pct": round(gap, 2), "days_ago": None}
    if a > b:
        for j in range(n - 1, max(1, n - max(1, int(fresh_days))) - 1, -1):
            p20, p60, c20, c60 = ma20[j - 1], ma60[j - 1], ma20[j], ma60[j]
            if None in (p20, p60, c20, c60):
                continue
            if p20 <= p60 and c20 > c60:
                res["days_ago"] = n - 1 - j
                res["state"] = "today" if j == n - 1 else "recent"
                return res
        res["state"] = "above"
        return res
    if abs(gap) <= float(near_pct):
        res["state"] = "near"
    return res


def evaluate_entry(bars: Sequence[Dict[str, Any]], profile: Dict[str, Any], *,
                   weekly_bars: Optional[Sequence[Dict[str, Any]]] = None) -> Dict[str, Any]:
    """1차 자동 진입 판정.

    bars: 당일 임시봉 포함 일봉 (GC·일봉 RSI 용).
    weekly_bars: 주봉 계산용 확정 일봉 (없으면 bars 에서 마지막 봉 제외).
    """
    p = merge_profile(profile)
    closes = [float(b["close"]) for b in bars]
    period = int(p["rsi_period"])
    d_rsi = wilder_rsi_series(closes, period)
    low = count_low_episodes(d_rsi, int(p["daily_lookback"]), float(p["rsi_daily_th"]), float(p["rsi_reset"]))

    wsrc = list(weekly_bars) if weekly_bars is not None else list(bars[:-1])
    w_min = None
    w_last = None
    if wsrc:
        weeks = resample_weekly(wsrc, last_week_closed=is_week_closed(wsrc[-1]["date"]))
        w_rsi = wilder_rsi_series([w.close for w in weeks], period)
        recent = [v for v in w_rsi[-int(p["weekly_lookback_weeks"]):] if v is not None]
        if recent:
            w_min = min(recent)
        w_last = w_rsi[-1] if w_rsi else None

    r1 = w_min is not None and w_min <= float(p["rsi_weekly_th"])
    r2 = low["count"] >= int(p["daily_low_count"])
    gc = gc_state(closes, int(p["gc_fresh_days"]), float(p["gc_near_pct"]))
    g = gc["state"] in ("today", "recent")
    return {
        "r1": r1,
        "r2": r2,
        "g": g,
        "ok": bool((r1 or r2) and g),
        "weekly_rsi_min": round(w_min, 2) if w_min is not None else None,
        "weekly_rsi": round(w_last, 2) if w_last is not None else None,
        "daily_rsi": round(d_rsi[-1], 2) if d_rsi and d_rsi[-1] is not None else None,
        "low_count": low["count"],
        "in_low": low["in_low"],
        "gc": gc,
    }


# ───────────────────────── 매도 판정 ─────────────────────────

def moving_averages(closes: Sequence[float]) -> Dict[str, Optional[float]]:
    out: Dict[str, Optional[float]] = {}
    for n in (5, 10, 15, 20, 60, 120):
        s = sma_series(closes, n)
        out[f"ma{n}"] = float(s[-1]) if s and s[-1] is not None else None
    return out


def _sell_ladder_side(lv: Dict[str, Any]) -> str:
    side = lv.get("side")
    if side in ("reach", "break"):
        return side
    return "break" if lv.get("type") == "ma" else "reach"


def _sell_ladder_arm(lv: Dict[str, Any]) -> str:
    arm = lv.get("arm")
    return arm if arm in ("none", "cross") else "none"


def normalize_sell_ladder(raw: Any) -> Dict[str, Any]:
    """매도사다리 설정 검증.

    levels: type=price|ma, side=reach(도달)|break(이탈), arm=none|cross(상회·하회 확인 후 발화),
    pct = 기준수량 대비 %. arm_pct>0 이면 이탈(break) 차수는 최고수익률이 그 % 이상일 때만 매도.
    stop_loss_price 는 평단보다 낮을 때 가격 도달 감시에서 잔량 전량 매도한다.
    """
    raw = raw if isinstance(raw, dict) else {}
    try:
        arm_pct = round(max(0.0, min(100.0, float(raw.get("arm_pct") or 0))), 2)
    except (TypeError, ValueError):
        arm_pct = 0.0
    try:
        stop_loss_price = max(0, int(float(raw.get("stop_loss_price") or 0)))
    except (TypeError, ValueError, OverflowError):
        stop_loss_price = 0
    levels: List[Dict[str, Any]] = []
    for lv in (raw.get("levels") or [])[:SELL_LADDER_MAX_LEVELS]:
        if not isinstance(lv, dict):
            continue
        try:
            pct = round(max(0.0, min(100.0, float(lv.get("pct") or 0))), 2)
            if pct <= 0:
                continue
            side = _sell_ladder_side(lv)
            arm = _sell_ladder_arm(lv)
            if lv.get("type") == "ma":
                ma = int(lv.get("ma") or 0)
                if ma not in SELL_LADDER_MAS:
                    continue
                offset = round(max(-30.0, min(30.0, float(lv.get("offset") or 0))), 2)
                levels.append({"type": "ma", "ma": ma, "offset": offset, "pct": pct, "side": side, "arm": arm})
            else:
                price = int(float(lv.get("price") or 0))
                if price <= 0:
                    continue
                levels.append({"type": "price", "price": price, "pct": pct, "side": side, "arm": arm})
        except (TypeError, ValueError):
            continue
    return {
        "enabled": bool(raw.get("enabled")) and bool(levels),
        "arm_pct": arm_pct,
        "stop_loss_price": stop_loss_price,
        "levels": levels,
    }


def sell_ladder_rule(idx: int, lv: Dict[str, Any]) -> str:
    side = _sell_ladder_side(lv)
    if lv.get("type") == "ma":
        off = float(lv.get("offset") or 0)
        suffix = format(off, "+g") if off else ""
        body = f"M{int(lv['ma'])}{suffix}"
        return f"L{idx + 1}:{body}" if side == "break" else f"L{idx + 1}:{body}^"
    body = f"P{int(lv['price'])}"
    return f"L{idx + 1}:{body}" if side == "reach" else f"L{idx + 1}:{body}v"


def sell_ladder_target(lv: Dict[str, Any], ma: Dict[str, Optional[float]]) -> Optional[int]:
    """차수의 현재 판정가. 이평 차수는 MA × (1 + offset%)."""
    if lv.get("type") == "ma":
        v = ma.get(f"ma{int(lv['ma'])}")
        return int(round(float(v) * (1.0 + float(lv.get("offset") or 0) / 100.0))) if v else None
    return int(lv["price"])


def evaluate_sell_ladder(plan: Dict[str, Any], *, price: float, hold: int,
                         ma: Dict[str, Optional[float]], avg: float = 0.0,
                         price_only: bool = False) -> Dict[str, Any]:
    """매도사다리 판정.

    - side=reach: 현재가 ≥ 목표가(도달), side=break: 현재가 < 목표가(이탈)
    - arm=cross: 활성 이후 반대편 확인(이탈→상회 후, 도달→하회 후) 뒤 무장
    - arm_pct>0: 이탈(break) 차수는 최고 수익률이 그 % 이상일 때만 매도
    - price_only=True(장중)면 가격 차수만 본다. 이평 차수는 15:05 판정
    """
    sl = normalize_sell_ladder(plan.get("sell_ladder"))
    flags = dict(plan.get("sell_flags") or {})
    arm_flags = dict(plan.get("sell_arm_flags") or {})
    base_qty = int(plan.get("base_qty") or 0)
    peak = float(plan.get("peak_pnl_pct") or 0.0)
    if avg and avg > 0 and price > 0:
        peak = max(peak, (float(price) / float(avg) - 1.0) * 100.0)
    arm_pct = float(sl.get("arm_pct") or 0.0)
    profit_ok = arm_pct <= 0 or peak >= arm_pct
    armed = bool(plan.get("armed")) or profit_ok
    sells: List[Dict[str, Any]] = []
    out = {
        "sells": sells, "armed": armed, "peak_pct": peak, "base_qty": base_qty,
        "flags": flags, "arm_flags": arm_flags, "ladder": True,
    }
    if not sl["enabled"] or hold <= 0 or price <= 0:
        return out
    stop_loss_price = int(sl.get("stop_loss_price") or 0)
    if (stop_loss_price > 0 and avg > stop_loss_price and price <= stop_loss_price):
        stop_rule = f"SL:P{stop_loss_price}"
        if not flags.get(stop_rule):
            sells.append({"rule": stop_rule, "qty": int(hold)})
            flags[stop_rule] = True
        out["flags"] = flags
        return out
    rules = [sell_ladder_rule(i, lv) for i, lv in enumerate(sl["levels"])]
    remaining = int(hold)
    for i, lv in enumerate(sl["levels"]):
        rule = rules[i]
        if flags.get(rule) or remaining <= 0:
            continue
        if price_only and lv["type"] == "ma":
            continue
        target = sell_ladder_target(lv, ma)
        if not target:
            continue
        side = _sell_ladder_side(lv)
        hit_reach = price >= target
        hit_break = price < target
        if _sell_ladder_arm(lv) == "cross":
            # 이탈 매도 → 먼저 위(도달)에서 무장, 도달 매도 → 먼저 아래(이탈)에서 무장
            if (hit_reach if side == "break" else hit_break):
                arm_flags[rule] = True
            if not arm_flags.get(rule):
                continue
        if side == "break" and not profit_ok:
            continue
        on_side = hit_reach if side == "reach" else hit_break
        if not on_side:
            continue
        if base_qty <= 0:
            base_qty = int(hold)
        last = all(flags.get(r) for j, r in enumerate(rules) if j != i)
        qty = remaining if last else min(remaining, max(1, int(base_qty * lv["pct"] / 100.0)))
        sells.append({"rule": rule, "qty": qty})
        remaining -= qty
        flags[rule] = True
    out["base_qty"] = base_qty
    out["arm_flags"] = arm_flags
    out["flags"] = flags
    out["armed"] = armed
    out["peak_pct"] = peak
    return out


def evaluate_exit(plan: Dict[str, Any], *, price: float, avg: float, hold: int,
                  ma: Dict[str, Optional[float]]) -> Dict[str, Any]:
    """익절 판정. 무장 전에는 매도하지 않고, 무장 후 S1~S3 만 판정한다. plan 은 변경하지 않는다.
    매도사다리가 켜져 있으면 S1~S3 대신 매도사다리로 판정한다.

    반환: {"sells": [{"rule", "qty"}], "armed", "peak_pct", "base_qty", "flags", "arm_flags"?}
    """
    if normalize_sell_ladder(plan.get("sell_ladder"))["enabled"]:
        return evaluate_sell_ladder(plan, price=price, hold=hold, ma=ma, avg=avg)
    prof = merge_profile(plan.get("profile"))
    flags = dict(plan.get("sell_flags") or {})
    armed = bool(plan.get("armed"))
    base_qty = int(plan.get("base_qty") or 0)
    peak = float(plan.get("peak_pnl_pct") or 0.0)
    sells: List[Dict[str, Any]] = []
    if hold <= 0 or avg <= 0 or price <= 0:
        return {"sells": sells, "armed": armed, "peak_pct": peak, "base_qty": base_qty, "flags": flags}

    pnl_pct = (price / avg - 1.0) * 100.0
    peak = max(peak, pnl_pct)
    if not armed and peak >= float(prof["tp_arm_pct"]):
        armed = True

    ma10, ma15, ma20 = ma.get("ma10"), ma.get("ma15"), ma.get("ma20")
    remaining = int(hold)

    if not armed:
        return {"sells": sells, "armed": armed, "peak_pct": peak, "base_qty": base_qty, "flags": flags}

    def _base() -> int:
        return base_qty if base_qty > 0 else int(hold)

    if not flags.get("S1") and ma10 is not None and price < ma10:
        base_qty = _base()
        qty = min(remaining, max(1, int(base_qty * float(prof["s1_ratio"]))))
        if qty > 0:
            sells.append({"rule": "S1", "qty": qty})
            remaining -= qty
        flags["S1"] = True
    if not flags.get("S2") and ma15 is not None and price < ma15:
        base_qty = _base()
        qty = min(remaining, max(1, int(base_qty * float(prof["s2_ratio"]))))
        if qty > 0:
            sells.append({"rule": "S2", "qty": qty})
            remaining -= qty
        flags["S2"] = True
    if not flags.get("S3") and ma20 is not None and price < ma20:
        base_qty = _base()
        if remaining > 0:
            sells.append({"rule": "S3", "qty": remaining})
            remaining = 0
        flags["S3"] = True
    return {"sells": sells, "armed": armed, "peak_pct": peak, "base_qty": base_qty, "flags": flags}


# ───────────────────────── 일일 판정 ─────────────────────────

def auto_fills(plan: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [f for f in plan.get("fills") or [] if not f.get("extra")]


def _num(v: Any) -> int:
    try:
        return abs(int(float(str(v or 0).replace(",", "").strip() or 0)))
    except (TypeError, ValueError):
        return 0


def execution_avg_price(rows: Sequence[Dict[str, Any]], order_id: str, *,
                        expected_qty: Optional[int] = None) -> Optional[int]:
    """ka10076 체결내역에서 주문번호의 가중평균 체결가. 체결 없으면 None."""
    key = str(order_id or "").strip().lstrip("0")
    if not key:
        return None
    qty = amt = 0
    for r in rows:
        if str(r.get("ord_no") or "").strip().lstrip("0") != key:
            continue
        q, px = _num(r.get("cntr_qty")), _num(r.get("cntr_pric"))
        if q > 0 and px > 0:
            qty += q
            amt += q * px
    if expected_qty is not None and qty != expected_qty:
        return None
    return int(round(amt / qty)) if qty else None


def last_fill_price(plan: Dict[str, Any]) -> Optional[int]:
    fills = plan.get("fills") or []
    if not fills:
        return None
    return int(fills[-1]["price"])


def judge_plan(plan: Dict[str, Any], *, price: float, bars: Sequence[Dict[str, Any]],
               weekly_bars: Optional[Sequence[Dict[str, Any]]], hold: int, avg: float,
               today: date) -> Dict[str, Any]:
    """하루 한 번(15:05) 판정 — 실행할 행동만 반환 (매도 우선, 매도한 날 매수 없음).

    반환: {"buy": {"step", "qty", "price", "reason"} | None, "sells": [...], "exit": {...},
           "entry": {...} | None, "trigger": int | None, "notes": [..]}
    """
    prof = merge_profile(plan.get("profile"))
    status = plan.get("status")
    closes = [float(b["close"]) for b in bars]
    ma = moving_averages(closes)
    out: Dict[str, Any] = {"buy": None, "sells": [], "exit": None, "entry": None, "trigger": None,
                           "ma": ma, "notes": []}
    if status in ("PAUSED", "DONE"):
        return out

    if status == "RSI_WAIT":
        ent = evaluate_entry(bars, prof, weekly_bars=weekly_bars)
        out["entry"] = ent
        if prof["entry_mode"] == "price":
            pe = evaluate_price_entry(plan, price=price)
            out["buy"] = pe["buy"]
            out["notes"].extend(pe["notes"])
        elif prof["entry_mode"] == "auto" and ent["ok"] and not plan.get("pending_buy"):
            block = buy_block_of(plan)
            if block:
                out["notes"].append(
                    f"매수 차단({block.get('kind')}): {block.get('reason') or '자동매수 중지'}"
                )
            else:
                qty = step_qty(plan, price, step=1)
                if qty > 0:
                    out["buy"] = {"step": 1, "qty": qty, "price": int(price), "reason": "1차 자동 진입"}
                else:
                    out["notes"].append("1차 수량 0 (예산 부족)")
        return out

    if hold > 0 and avg > 0:
        ex = evaluate_exit(plan, price=price, avg=avg, hold=hold, ma=ma)
        out["exit"] = ex
        out["sells"] = ex["sells"]

    if out["sells"]:
        return out
    add = evaluate_add_buy(plan, price=price, today=today, bars=bars)
    if "add_watch" in add:
        out["add_watch"] = add["add_watch"]
    out["trigger"] = add["trigger"]
    out["buy"] = add["buy"]
    out["notes"].extend(add["notes"])
    return out


def is_no_cash_failure(reason: Optional[str]) -> bool:
    """계좌 예수금/투자가능현금 부족으로 매수가 막힌 실패인지."""
    s = str(reason or "")
    return ("매수 가능 금액 없음" in s) or ("매수 가능 금액 부족" in s)


def buy_block_of(plan: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """자동 매수 차단 상태. kind=no_cash 이면 예수금 부족으로 재시도 금지."""
    if not plan:
        return None
    block = plan.get("buy_block")
    if not isinstance(block, dict) or not block.get("kind"):
        return None
    return block


def is_buy_blocked(plan: Optional[Dict[str, Any]]) -> bool:
    return buy_block_of(plan) is not None


def set_buy_block(
    plan: Dict[str, Any],
    *,
    kind: str,
    reason: str,
    step: Optional[int] = None,
    at: Optional[str] = None,
) -> bool:
    """차단 설정. 이미 같은 kind면 False(신규 아님)."""
    prev = buy_block_of(plan)
    if prev and str(prev.get("kind")) == str(kind):
        # 사유만 최신으로 갱신
        plan["buy_block"] = {
            **prev,
            "reason": str(reason or prev.get("reason") or ""),
            "step": int(step) if step is not None else prev.get("step"),
            "at": at or prev.get("at") or _now_iso(),
        }
        return False
    plan["buy_block"] = {
        "kind": str(kind),
        "reason": str(reason or ""),
        "step": int(step) if step is not None else None,
        "at": at or _now_iso(),
    }
    return True


def clear_buy_block(plan: Dict[str, Any]) -> bool:
    if not plan.get("buy_block"):
        return False
    plan["buy_block"] = None
    return True


def evaluate_price_entry(plan: Dict[str, Any], *, price: float) -> Dict[str, Any]:
    """가격 도달 1차 진입 판정 — 현재가 ≤ entry_price 이면 1차 매수 (장중 감시 · 15:05 판정 공용).

    반환: {"buy": {...} | None, "target": int | None, "notes": [..]}
    """
    out: Dict[str, Any] = {"buy": None, "target": None, "notes": []}
    prof = merge_profile(plan.get("profile"))
    if prof["entry_mode"] != "price" or plan.get("status") != "RSI_WAIT":
        return out
    target = int(prof["entry_price"])
    if target <= 0:
        out["notes"].append("매수 목표가 미설정")
        return out
    out["target"] = target
    if plan.get("pending_buy") or not price or price <= 0 or price > target:
        return out
    block = buy_block_of(plan)
    if block:
        out["notes"].append(f"매수 차단({block.get('kind')}): {block.get('reason') or '자동매수 중지'}")
        return out
    qty = step_qty(plan, price, step=1)
    if qty > 0:
        out["buy"] = {"step": 1, "qty": qty, "price": int(price),
                      "reason": f"1차 가격 도달 (현재가 {int(price):,} ≤ 목표가 {target:,})"}
    else:
        out["notes"].append("1차 수량 0 (예산 부족)")
    return out


def evaluate_add_buy(plan: Dict[str, Any], *, price: float, today: date,
                     bars: Optional[Sequence[Dict[str, Any]]] = None) -> Dict[str, Any]:
    """추가 매수 판정 — 장중 감시·15:05·미리보기 공용. 계획을 직접 수정하지 않는다.

    반환: {"buy": {...} | None, "trigger": int | None, "notes": [..]}
    """
    out: Dict[str, Any] = {"buy": None, "trigger": None, "notes": []}
    prof = merge_profile(plan.get("profile"))
    if plan.get("status") != "ACTIVE" or plan.get("pending_buy") or plan.get("pending_sell"):
        return out
    if plan.get("add_buy_paused"):
        out["notes"].append("자동 추가매수 보류 중")
        return out
    if collapse_active(plan):
        out["notes"].append(collapse_reason(plan))
        return out
    if plan.get("last_buy_date") == today.isoformat():
        return out
    block = buy_block_of(plan)
    if block:
        out["notes"].append(f"매수 차단({block.get('kind')}): {block.get('reason') or '자동매수 중지'}")
        return out
    n_auto = len(auto_fills(plan))
    if n_auto >= int(prof["max_steps"]):
        return out
    trig = plan_trigger(plan)
    if not trig or not price or price <= 0:
        return out
    out["trigger"] = trig
    step = n_auto + 1
    rule = step_rule(plan, step)
    if rule["mode"] == "invalid":
        out["notes"].append("추가매수 조건 설정 확인 필요")
        return out
    cap = None
    if rule["mode"] == "instant":
        if price > trig:
            return out
        reason = f"{step}차 추가 (현재가 {int(price):,} ≤ 트리거 {trig:,})"
    else:
        cap = confirmation_cap(trig, rule)
        result = check_confirmation(rule=rule, step=step, trigger=trig, cap=cap, price=int(price),
                                    today=today, bars=bars or [], previous=plan.get("add_watch"))
        out["add_watch"] = result["watch"]
        if not result["ready"]:
            out["notes"].append(result["note"])
            return out
        reason = f"{step}차 확인 매수 · {result['note']} · 상한 {cap:,}원"
    qty = step_qty(plan, price, step=step)
    if qty > 0:
        out["buy"] = {"step": step, "qty": qty, "price": int(price), "reason": reason}
        if cap is not None:
            out["buy"]["cap"] = cap
    else:
        out["notes"].append("추가 수량 0 (예산 부족)")
    return out


# ───────────────────────── 상태 저장소 ─────────────────────────

def _now_iso() -> str:
    try:
        from utils.datetime_kst import now_kst

        return now_kst().replace(microsecond=0).isoformat()
    except Exception:
        return datetime.now().replace(microsecond=0).isoformat()


@contextmanager
def _state_file_lock(path: Path) -> Iterator[None]:
    lock_path = path.with_suffix(path.suffix + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as lock_file:
        if os.name == "nt":
            import msvcrt

            lock_file.seek(0)
            if not lock_file.read(1):
                lock_file.seek(0)
                lock_file.write(b"\0")
                lock_file.flush()
            lock_file.seek(0)
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _state_digest(raw: Optional[bytes]) -> Optional[str]:
    return hashlib.sha256(raw).hexdigest() if raw is not None else None


def _plan_summary(data: Dict[str, Any]) -> List[Dict[str, Any]]:
    plans = data.get("plans") or {}
    return [
        {
            "id": plan_id,
            "code": plan.get("code"),
            "name": plan.get("name"),
            "status": plan.get("status"),
            "fills": len(plan.get("fills") or []),
        }
        for plan_id, plan in sorted(plans.items())
    ]


def _audit_state(action: str, *, audit_path: Path = _AUDIT_LOG_PATH, **details: Any) -> None:
    audit_path.parent.mkdir(parents=True, exist_ok=True)
    frame = next(
        (f for f in inspect.stack(context=0)[2:] if Path(f.filename).resolve() != Path(__file__).resolve()),
        None,
    )
    entry = {
        "at": datetime.now().astimezone().isoformat(timespec="milliseconds"),
        "time_ns": time.time_ns(),
        "action": action,
        "pid": os.getpid(),
        "ppid": os.getppid(),
        "executable": sys.executable,
        "argv": sys.argv,
        "caller": (
            {"file": str(Path(frame.filename).resolve()), "line": frame.lineno, "function": frame.function}
            if frame
            else None
        ),
        **details,
    }
    encoded = (json.dumps(entry, ensure_ascii=False, default=str) + "\n").encode("utf-8")
    fd = os.open(str(audit_path), os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
    try:
        os.write(fd, encoded)
        os.fsync(fd)
    finally:
        os.close(fd)


class LadderStateConflictError(RuntimeError):
    pass


class LadderStore:
    """logs/_rsi_ladder_state.json — enabled · plans · events · last_judge."""

    MAX_EVENTS = 300

    def __init__(self, path: Optional[Path] = None):
        self.path = path or _STATE_PATH
        self.audit_path = _AUDIT_LOG_PATH if path is None else path.with_name(path.stem + "_audit.jsonl")
        self.lock = threading.RLock()
        self.data: Dict[str, Any] = {}
        self._persisted_digest: Optional[str] = None
        self._observed_external_digest: Optional[str] = None
        self._instance_id = uuid.uuid4().hex
        self._loaded_at_ns = 0
        self.load()

    @staticmethod
    def _empty() -> Dict[str, Any]:
        return {"enabled": False, "plans": {}, "events": [], "last_judge": {}, "last_summary": ""}

    def load(self) -> None:
        data = self._empty()
        with _state_file_lock(self.path):
            raw_bytes = self.path.read_bytes() if self.path.exists() else None
        if raw_bytes is not None:
            try:
                raw = json.loads(raw_bytes.decode("utf-8"))
                if not isinstance(raw, dict):
                    raise ValueError("state root is not an object")
                data.update(raw)
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                backup = self.path.with_name(
                    f"{self.path.stem}_corrupt_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}{self.path.suffix}"
                )
                backup.write_bytes(raw_bytes)
                _audit_state(
                    "LOAD_ERROR",
                    audit_path=self.audit_path,
                    store_instance=self._instance_id,
                    state_path=str(self.path.resolve()),
                    digest=_state_digest(raw_bytes),
                    backup_path=str(backup.resolve()),
                    error=str(exc),
                )
                raise RuntimeError(
                    f"매수사다리 상태 파일이 손상되어 빈 상태로 초기화하지 않았습니다: {self.path}"
                ) from exc
        self.data = data
        self._persisted_digest = _state_digest(raw_bytes)
        self._loaded_at_ns = time.time_ns()
        _audit_state(
            "LOAD",
            audit_path=self.audit_path,
            store_instance=self._instance_id,
            state_path=str(self.path.resolve()),
            digest=self._persisted_digest,
            plans=_plan_summary(data),
        )

    def save(self) -> None:
        with self.lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            payload = json.dumps(self.data, ensure_ascii=False, indent=2, default=str).encode("utf-8")
            new_digest = _state_digest(payload)
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")
            with _state_file_lock(self.path):
                current = self.path.read_bytes() if self.path.exists() else None
                current_digest = _state_digest(current)
                if current_digest != self._persisted_digest:
                    backup = None
                    if current is not None:
                        backup_path = self.path.with_name(
                            f"{self.path.stem}_conflict_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}_{os.getpid()}{self.path.suffix}"
                        )
                        backup_path.write_bytes(current)
                        backup = str(backup_path.resolve())
                    try:
                        disk_data = json.loads(current.decode("utf-8")) if current else self._empty()
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        disk_data = self._empty()
                    if not isinstance(disk_data, dict):
                        disk_data = self._empty()
                    _audit_state(
                        "SAVE_CONFLICT",
                        audit_path=self.audit_path,
                        store_instance=self._instance_id,
                        state_path=str(self.path.resolve()),
                        expected_digest=self._persisted_digest,
                        actual_digest=current_digest,
                        attempted_digest=new_digest,
                        disk_plans=_plan_summary(disk_data),
                        attempted_plans=_plan_summary(self.data),
                        backup_path=backup,
                    )
                    self.data = disk_data
                    self._persisted_digest = current_digest
                    logger.error(
                        "[LADDER] 상태 파일이 다른 프로세스에서 변경되어 저장을 차단했습니다: %s",
                        self.path,
                    )
                    raise LadderStateConflictError(
                        "매수사다리 상태 파일이 다른 프로세스에서 변경되었습니다. "
                        "덮어쓰기를 막았으며 감사 로그와 충돌 백업을 확인하세요."
                    )

                caller = next(
                    (
                        f
                        for f in inspect.stack(context=0)[1:]
                        if Path(f.filename).resolve() != Path(__file__).resolve()
                    ),
                    None,
                )
                try:
                    previous_data = json.loads(current.decode("utf-8")) if current else self._empty()
                except (UnicodeDecodeError, json.JSONDecodeError):
                    previous_data = self._empty()
                if not isinstance(previous_data, dict):
                    previous_data = self._empty()
                audit = {
                    "store_instance": self._instance_id,
                    "state_path": str(self.path.resolve()),
                    "previous_digest": current_digest,
                    "new_digest": new_digest,
                    "previous_plans": _plan_summary(previous_data),
                    "new_plans": _plan_summary(self.data),
                    "caller": (
                        {
                            "file": str(Path(caller.filename).resolve()),
                            "line": caller.lineno,
                            "function": caller.function,
                        }
                        if caller
                        else None
                    ),
                }
                _audit_state("SAVE_BEGIN", audit_path=self.audit_path, **audit)
                try:
                    with tmp.open("wb") as stream:
                        stream.write(payload)
                        stream.flush()
                        os.fsync(stream.fileno())
                    tmp.replace(self.path)
                except Exception as exc:
                    _audit_state("SAVE_ERROR", audit_path=self.audit_path, error=str(exc), **audit)
                    raise
                self._persisted_digest = new_digest
                _audit_state("SAVE_COMMIT", audit_path=self.audit_path, **audit)

    def verify_disk_state(self) -> bool:
        with self.lock, _state_file_lock(self.path):
            current = self.path.read_bytes() if self.path.exists() else None
            current_digest = _state_digest(current)
            if current_digest == self._persisted_digest:
                self._observed_external_digest = None
                return False
            if current_digest == self._observed_external_digest:
                return True

            backup = None
            disk_data = self._empty()
            if current is not None:
                backup_path = self.path.with_name(
                    f"{self.path.stem}_external_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}_{os.getpid()}{self.path.suffix}"
                )
                backup_path.write_bytes(current)
                backup = str(backup_path.resolve())
                try:
                    parsed = json.loads(current.decode("utf-8"))
                    if isinstance(parsed, dict):
                        disk_data.update(parsed)
                except (UnicodeDecodeError, json.JSONDecodeError):
                    pass

            matching_commit = None
            if self.audit_path.exists():
                for line in reversed(self.audit_path.read_text(encoding="utf-8").splitlines()[-1000:]):
                    try:
                        entry = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if (
                        entry.get("action") == "SAVE_COMMIT"
                        and entry.get("state_path") == str(self.path.resolve())
                        and entry.get("new_digest") == current_digest
                        and entry.get("store_instance") != self._instance_id
                        and int(entry.get("time_ns") or 0) > self._loaded_at_ns
                    ):
                        matching_commit = {
                            "at": entry.get("at"),
                            "pid": entry.get("pid"),
                            "ppid": entry.get("ppid"),
                            "argv": entry.get("argv"),
                            "caller": entry.get("caller"),
                        }
                        break

            _audit_state(
                "EXTERNAL_CHANGE",
                audit_path=self.audit_path,
                store_instance=self._instance_id,
                state_path=str(self.path.resolve()),
                expected_digest=self._persisted_digest,
                actual_digest=current_digest,
                in_memory_plans=_plan_summary(self.data),
                disk_plans=_plan_summary(disk_data),
                matching_commit=matching_commit,
                attribution="audited_writer" if matching_commit else "unattributed_external_writer",
                backup_path=backup,
            )
            logger.error(
                "[LADDER] 상태 파일의 미반영 변경을 감지했습니다 (기록된 저장 주체: %s): %s",
                "확인됨" if matching_commit else "확인 불가",
                self.path,
            )
            self._observed_external_digest = current_digest
            return True

    # enabled
    @property
    def enabled(self) -> bool:
        return bool(self.data.get("enabled"))

    def set_enabled(self, on: bool) -> None:
        self.data["enabled"] = bool(on)
        self.add_event(None, "SYSTEM", f"자동 감시 {'ON' if on else 'OFF'}")

    # plans
    def plans(self) -> Dict[str, Dict[str, Any]]:
        return self.data.setdefault("plans", {})

    def get(self, plan_id: str) -> Optional[Dict[str, Any]]:
        return self.plans().get(str(plan_id))

    def open_plan_for(self, code: str) -> Optional[Dict[str, Any]]:
        for p in self.plans().values():
            if p.get("code") == code and p.get("status") in OPEN_STATUSES:
                return p
        return None

    def create_plan(self, *, code: str, name: str, budget: int, profile: Dict[str, Any],
                    memo: str = "") -> Dict[str, Any]:
        pid = uuid.uuid4().hex[:10]
        plan = {
            "id": pid,
            "code": code,
            "name": name,
            "budget": int(budget),
            "profile": merge_profile(profile),
            "status": "RSI_WAIT",
            "created_at": _now_iso(),
            "memo": memo,
            "fills": [],
            "sells": [],
            "sell_flags": {},
            "armed": False,
            "base_qty": 0,
            "peak_pnl_pct": 0.0,
            "pending_buy": None,
            "pending_sell": None,
            "buy_block": None,
            "add_buy_paused": False,
            "trend_collapse": None,
            "last_buy_date": None,
            "paused_from": None,
            "last_judge": None,
        }
        self.plans()[pid] = plan
        self.add_event(pid, "CREATE", f"{name}({code}) 사다리 생성 · 예산 {int(budget):,}원")
        return plan

    def delete_plan(self, plan_id: str) -> bool:
        if self.plans().pop(str(plan_id), None) is None:
            return False
        self.save()
        return True

    # events
    def add_event(self, plan_id: Optional[str], kind: str, msg: str, *, save: bool = True) -> None:
        ev = {"ts": _now_iso(), "plan_id": plan_id, "kind": kind, "msg": msg}
        if plan_id:
            p = self.get(plan_id)
            if p:
                ev["code"] = p.get("code")
                ev["name"] = p.get("name")
        events = self.data.setdefault("events", [])
        events.append(ev)
        if len(events) > self.MAX_EVENTS:
            del events[: len(events) - self.MAX_EVENTS]
        if save:
            self.save()


_STORE: Optional[LadderStore] = None


def get_ladder_store() -> LadderStore:
    global _STORE
    if _STORE is None:
        _STORE = LadderStore()
    return _STORE


def reset_ladder_store() -> None:
    global _STORE
    _STORE = None
