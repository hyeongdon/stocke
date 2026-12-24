"""매수사다리 비교 전용 계산. 주문, 감시 상태, 체결 이력을 변경하지 않는다."""
from __future__ import annotations

from statistics import mean

from utils.ladder_confirmation import step_rule
from utils.rsi_ladder import (
    auto_fills, bars_with_today, confirmation_cap, evaluate_add_buy, judge_plan,
    last_fill_price, next_trigger, plan_step_gaps, plan_trigger, step_budget, tick_size,
)
from utils.rwm_bowl import wilder_rsi_series


def _day(value):
    return str(value).replace("-", "")[:8]


def _relative(bars, points):
    """종목과 지수의 최근 6개 거래일이 같을 때만 5일 수익률을 비교한다."""
    dates = [_day(b["date"]) for b in bars[-6:]]
    index = {_day(p["date"]): p["close"] for p in points if p.get("close") and p["close"] > 0}
    if sorted(d for d in index if d <= dates[-1])[-6:] != dates:
        return None
    stock = bars[-1]["close"] / bars[-6]["close"]
    bench = index[dates[-1]] / index[dates[0]]
    return round((stock - bench) * 100, 2)


def _gap(bars, price):
    ranges = [max(b["high"], a["close"]) - min(b["low"], a["close"])
              for a, b in zip(bars[-15:-1], bars[-14:])]
    return round(min(12, max(3, mean(ranges) * 150 / price)), 2)


def _signals(bars, history, program_turn, price, live):
    closes = [b["close"] for b in bars]
    volumes = [b.get("volume") or 0 for b in bars]
    dated = {_day(row["date"]): row for row in history if row.get("date")}
    recent = [dated.get(_day(b["date"]), {}) for b in bars[-3:]]
    foreign = [r.get("foreign_net") for r in recent]
    institution = [r.get("institution_net") for r in recent]
    volume_ok = min(volumes[-21:]) > 0
    last = bars[-1]
    ma60 = [mean(closes[i-60:i]) for i in range(len(closes)-10, len(closes)+1, 5)]
    risks = {
        "60일선 하락 가속": ma60[2] < ma60[1] and ma60[2]-ma60[1] < ma60[1]-ma60[0],
        "5일 연속 120일선 하회": all(closes[i] < mean(closes[i-119:i+1])
                                      for i in range(len(closes)-5, len(closes))),
        "60일 종가 신저가": closes[-1] < min(closes[-60:-1]),
        "거래량 3배·5% 이상 음봉": (volumes[-1] >= 3 * mean(volumes[-21:-1])
                                 and last["close"] <= last["open"] * .95) if volume_ok else None,
        "외국인·기관 3일 연속 순매도": (max(foreign + institution) < 0
                                   if None not in foreign + institution else None),
    }
    # 최근 5일과 직전 15일의 종가 저점을 각각 찾고 그 날의 RSI를 비교한다.
    rsi = wilder_rsi_series(closes)
    prev = min(range(-20, -5), key=closes.__getitem__)
    curr = min(range(-5, 0), key=closes.__getitem__)
    factors = [
        ("외국인 3일 순매수", 20, sum(foreign) > 0 if None not in foreign else None),
        ("기관 3일 순매수", 20, sum(institution) > 0 if None not in institution else None),
        ("프로그램 순매수 전환", 15, program_turn),
        ("하락 중 거래량 감소", 15, (closes[-1] < closes[-2] and volumes[-1] < volumes[-2])
         if volume_ok else None),
        ("전일 고가 돌파", 15, price > bars[-1 if live else -2]["high"]),
        ("RSI 상승 다이버전스", 15, closes[curr] < closes[prev] and rsi[curr] > rsi[prev]),
    ]
    return risks, [{"label": name, "weight": weight, "hit": hit} for name, weight, hit in factors]


def _rotation(plan, hold, avg, price):
    """가장 최근 정규 차수의 절반만 회전. 이미 매도된 수량은 보수적으로 먼저 차감."""
    fills = auto_fills(plan)
    if len(fills) < 2 or plan["fills"][-1].get("extra"):
        return None
    last = fills[-1]
    remaining = min(hold, last["qty"] - sum(s["qty"] for s in plan.get("sells") or []))
    qty = remaining // 2
    if qty < 1:
        return None
    cost = last["price"]
    # +5% 이상인 첫 유효 호가로 올림.
    target = (cost * 105 + 99) // 100
    tick = tick_size(target)
    target = (target + tick - 1) // tick * tick
    sale = max(price, target)
    return {
        "step": len(fills), "qty": qty, "target": target, "ready": price >= target,
        "sell_price": sale, "reserve": qty * sale, "rebuy_price": cost,
        "lot_pnl": (sale - cost) * qty, "account_pnl": round((sale - avg) * qty),
    }


def _decision(action, reason, qty=0):
    return {"action": action, "reason": reason, "qty": qty}


def compare(plan, *, bars, price, today, live, hold, avg, market, points, history, program_turn):
    """bars는 최근 확정 일봉만. 당일 임시봉은 기존 규칙과 가격 비교에만 사용한다."""
    if len(bars) < 124 or price <= 0 or hold <= 0 or avg <= 0:
        raise ValueError("확정 일봉 124개와 현재가·보유 수량·평단이 필요합니다.")
    decision_bars = bars_with_today(bars, today, price) if live else bars
    base = judge_plan(plan, price=price, bars=decision_bars, weekly_bars=None,
                      hold=hold, avg=avg, today=today)
    gap = _gap(bars, price)
    rs = _relative(bars, points) if market else None
    risks, factors = _signals(bars, history, program_turn, price, live)
    score = sum(f["weight"] for f in factors if f["hit"])
    rotation = _rotation(plan, hold, avg, price)
    trigger = plan_trigger(plan)
    dynamic = next_trigger(last_fill_price(plan), gap) if trigger else None
    result = {
        "date": bars[-1]["date"].isoformat(), "live": live, "price": price,
        "market": market, "relative_pp": rs, "risks": risks, "factors": factors,
        "score": score, "gap_pct": gap, "trigger": trigger, "dynamic_trigger": dynamic,
        "rotation": rotation,
    }
    if plan.get("pending_sell") or plan.get("pending_buy"):
        original = _decision("hold", "기존 주문 체결 대기")
    elif base["sells"]:
        original = _decision("sell", "기존 매도 규칙 우선", sum(s["qty"] for s in base["sells"]))
    elif base["buy"] and (live or "add_watch" not in base):
        original = _decision("buy", base["buy"]["reason"], base["buy"]["qty"])
    else:
        original = _decision("hold", " · ".join(base["notes"]) or "매수·매도 조건 미충족")
    result["original"] = original

    def decide():
        if plan.get("pending_sell") or plan.get("pending_buy") or base["sells"]:
            return original
        if rotation and rotation["ready"]:
            return _decision("sell", f"{rotation['step']}차 +5% 도달 · 잔여 수량 절반 회전", rotation["qty"])
        if not dynamic or plan["status"] != "ACTIVE":
            return _decision("hold", "남은 자동 매수 차수 없음")
        if plan.get("add_buy_paused") or plan.get("buy_block"):
            return _decision("hold", "계획의 추가매수 보류·차단 유지")
        if plan.get("last_buy_date") == today.isoformat():
            return _decision("hold", "오늘 이미 매수한 계획")
        if sum(v is True for v in risks.values()) >= 2:
            return _decision("hold", "추세 붕괴 신호 2개 이상")
        if rs is None:
            return _decision("hold", "시장 또는 동일 거래일 지수 데이터 부족")
        if rs <= -5:
            return _decision("hold", "5일 상대강도 −5%p 이하")
        if any(f["hit"] is None for f in factors):
            return _decision("hold", "수급·거래량 자료 부족 · 점수 미확정")
        if score < 40:
            return _decision("hold", "수급 점수 40점 미만")

        step = len(auto_fills(plan)) + 1
        rule = step_rule(plan, step)
        # 확인형은 실제 관측 이력을 임의의 ATR 기준가로 옮기지 않는다.
        if rule["mode"] != "instant":
            if not live or not base["buy"]:
                return _decision("hold", "기존 차수의 실시간 반등 확인 대기")
            if price > confirmation_cap(dynamic, rule):
                return _decision("hold", "ATR 기준 확인 매수 상한 초과")
        else:
            gaps = plan_step_gaps(plan)
            gaps[step - 2] = gap
            add = evaluate_add_buy({**plan, "step_gaps": gaps}, price=price, today=today)
            if not add["buy"]:
                return _decision("hold", " · ".join(add["notes"]) or "ATR 기준가 미도달")
        if score < 60 and price <= bars[-1 if live else -2]["high"]:
            return _decision("hold", "40~59점 · 전일 고가 돌파 대기")
        pct = 100 if score >= 80 else 50
        qty = step_budget(plan, step) * pct // (100 * price)
        if qty < 1:
            return _decision("hold", "배정 금액으로 1주 매수 불가")
        return _decision("buy", f"{step}차 · 수급 {score}점 · 차수 예산 {pct}%", qty)

    result["shadow"] = decide()
    return result
