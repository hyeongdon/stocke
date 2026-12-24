"""2차 이후 자동매수 조건. 계산 결과는 호출자가 실제 감시일 때만 저장한다."""
from datetime import date, datetime, time
from typing import Optional, Sequence

from utils.rwm_bowl import wilder_rsi_series


MODES = {
    "instant": "가격 도달 즉시", "rebound": "저점 반등", "ma5": "5일선 돌파",
    "ma10": "10일선 돌파", "ma20": "20일선 돌파", "rsi30": "RSI 30 회복",
    "prev_high": "전일 고가 돌파",
}


def normalize_rules(raw, count: int) -> list:
    """2차부터 순서대로 저장. 구형 계획만 설정 없이 즉시 매수로 취급한다."""
    if raw is None:
        return [{"mode": "instant"} for _ in range(count)]
    if not isinstance(raw, list) or len(raw) != count:
        raise ValueError("추가매수 조건 수와 차수 수가 일치하지 않습니다.")
    rules = []
    for item in raw:
        if not isinstance(item, dict) or not isinstance(item.get("mode"), str) or item["mode"] not in MODES:
            raise ValueError("지원하지 않는 추가매수 조건입니다.")
        mode = item["mode"]
        rule = {"mode": mode}
        for key, default, minimum, maximum in (("cap_pct", 0, 0, 10), ("rebound_pct", 2, 0.1, 30)):
            if mode == "instant" or (key == "rebound_pct" and mode != "rebound"):
                continue
            v = item.get(key, default)
            if type(v) not in (int, float) or not minimum <= v <= maximum or round(v, 2) != v:
                raise ValueError(f"{len(rules) + 2}차 비율은 {minimum}~{maximum}% (소수 둘째 자리까지)입니다.")
            rule[key] = v
        rules.append(rule)
    return rules


def step_rule(plan: dict, step: int) -> dict:
    profile = plan.get("profile") or {}
    rules = profile.get("add_rules")
    if step < 2 or rules is None:
        return {"mode": "instant"}
    if not isinstance(rules, list) or step - 2 >= len(rules):
        return {"mode": "invalid"}
    try:
        return normalize_rules([rules[step - 2]], 1)[0]
    except ValueError:
        return {"mode": "invalid"}


def _indicator(mode: str, bars: Sequence[dict], today: date, price: int):
    """장중 여러 번 확인해도 오늘 봉은 한 번만 포함한다."""
    from utils.market_hours import daily_bar_settled_date

    prev = [b for b in bars if b.get("date") and b["date"] < today]
    expected = daily_bar_settled_date(datetime.combine(today, time(7)))
    if not prev or prev[-1]["date"] != expected:
        return None
    if mode == "prev_high":
        high = prev[-1].get("high")
        return (price, high) if high and high > 0 else None
    closes = [float(b["close"]) for b in prev] + [price]
    if mode == "rsi30":
        rsi = wilder_rsi_series(closes, 14)[-1]
        return (rsi, 30) if rsi is not None else None
    n = int(mode[2:])
    return (price, sum(closes[-n:]) / n) if len(closes) >= n else None


def check_confirmation(*, rule: dict, step: int, trigger: int, cap: int, price: int,
                       today: date, bars: Sequence[dict], previous: Optional[dict]) -> dict:
    """도달 후 관측 저점/돌파 전 상태를 추적한다. 최초 관측 자체는 돌파가 아니다."""
    mode = rule["mode"]
    key = {"step": step, "trigger": trigger, "rule": rule}
    old = previous or {}
    if any(old.get(k) != v for k, v in key.items()):
        old = {}
    if price > cap or (not old and price > trigger):
        return {"watch": None, "ready": False, "note": "상한 초과 · 기준가 재도달 대기" if old else "기준가 미도달"}
    low = min(old.get("low", price), price)
    watch = {**key, "low": low, "cap": cap, "since": old.get("since", today.isoformat())}
    if mode == "rebound":
        # 부동소수 오차로 정확히 기준에 닿은 가격이 탈락하지 않도록 0.01% 단위 정수 계산.
        target = (low * (10000 + round(rule["rebound_pct"] * 100)) + 9999) // 10000
        watch["target"] = target
        ready = price >= target
        note = f"관측 저점 {low:,}원 · +{rule['rebound_pct']:g}% ({target:,}원 이상)"
    else:
        indicator = _indicator(mode, bars, today, price)
        if indicator is None:
            ready, note = False, "전 거래일 일봉 또는 지표 데이터 부족"
        else:
            value, line = indicator
            # 전일 고가는 날짜가 바뀌면 기준선도 바뀐다. 새 선 아래에서 다시 확인한다.
            was_below = old.get("below") and (mode != "prev_high" or old.get("line") == line)
            ready = bool(was_below and value > line)
            watch.update(below=value <= line, line=line)
            note = (f"RSI(14) {value:.2f} · 30 상향 돌파" if mode == "rsi30"
                    else f"{MODES[mode]} · 기준 {line:,.2f}원")
            if not ready and value > line:
                note += " · 기준 이하 관측 필요"
    watch["note"] = note
    return {"watch": watch, "ready": ready, "note": note}
