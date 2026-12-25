"""매수사다리 장중 가격 감시 한 회차의 필요 현금 추정. 주문·계획 변경 없음."""
from datetime import date
from typing import Any, Dict, Optional

from utils.ladder_collapse import collapse_active, collapse_reason
from utils.ladder_confirmation import MODES, step_rule
from utils.rsi_ladder import (
    auto_fills, buy_block_of, evaluate_add_buy, evaluate_sell_ladder, last_fill_price,
    merge_profile, plan_trigger, sell_rule_label, tick_floor,
)

CASH_DROPS = (0, 2, 3, 5, 7, 10)
ALERT_DROP = 3


def available_cash(balance: Optional[dict], settings: Any) -> Optional[int]:
    """매수 검증과 동일하게 현금 유보 후 D+2 상한 적용. 누락·만료는 0원과 구분."""
    from utils.auto_trade_sizing import compute_investable_cash

    if not balance or balance.get("_error") or balance.get("_stale") or balance.get("_stale_reason") or settings is None:
        return None
    try:
        deposit, d2 = (int(str(balance[k]).strip().replace(",", "")) for k in ("entr", "d2_entra"))
    except (KeyError, ValueError):
        return None
    investable, _ = compute_investable_cash(deposit, settings)
    return max(0, min(investable, d2))


def cash_row(plan: dict, pos: dict, current: Optional[int], drop: int, today: date,
             *, other_strategy: bool = False) -> Dict[str, Any]:
    step = len(auto_fills(plan)) + 1
    profile = merge_profile(plan.get("profile"))
    last = last_fill_price(plan)
    trigger = plan_trigger(plan)
    price = tick_floor((current or 0) * (100 - drop) / 100)
    row = dict(id=plan["id"], name=plan.get("name") or plan["code"], code=plan["code"],
               current=current, price=price or None, trigger=trigger, step=step,
               qty=0, amount=0, incomplete=False)
    hold, avg = int(pos.get("qty") or 0), int(pos.get("avg") or 0)
    status = plan.get("status")
    if plan.get("pending_sell") or plan.get("pending_buy"):
        return dict(row, reason="주문 대기 중")
    if status != "ACTIVE":
        return dict(row, reason={"PAUSED": "전체 정지", "FULL": "차수 소진",
                                "EXITING": "매도 진행"}.get(status, "추가매수 대상 아님"))
    if other_strategy:
        return dict(row, reason="다른 전략 보유")
    if step > profile["max_steps"]:
        return dict(row, reason="차수 소진")
    if price and hold and avg:
        sell = evaluate_sell_ladder(plan, price=price, hold=hold, avg=avg, ma={}, price_only=True)
        if sell["sells"]:
            return dict(row, reason="매도 우선 · " + sell_rule_label(sell["sells"][0]["rule"]))
    if plan.get("add_buy_paused"):
        return dict(row, reason="자동 추가매수 보류")
    if collapse_active(plan):
        return dict(row, reason=collapse_reason(plan, detail=False))
    if buy_block_of(plan):
        return dict(row, reason="매수 차단")
    if plan.get("last_buy_date") == today.isoformat():
        return dict(row, reason="오늘 이미 매수")
    if not hold or not avg or not last:
        return dict(row, reason="보유·체결 정보 확인 필요", incomplete=True)
    if not price:
        return dict(row, reason="시세 재조회 필요", incomplete=True)
    rule = step_rule(plan, step)
    mode = rule["mode"]
    if mode != "instant" and ((trigger and price <= trigger) or plan.get("add_watch")):
        # 한 시점의 가정가로는 미래 저점이나 지표 돌파를 확정할 수 없다.
        return dict(row, reason=MODES.get(mode, "설정 확인") + " 조건부 · 합계 제외", conditional=True)
    result = evaluate_add_buy(plan, price=price, today=today)
    buy = result["buy"]
    if not buy:
        return dict(row, reason=" · ".join(result["notes"]) or "기준가 미도달")
    return dict(row, reason="추가매수 대상", qty=buy["qty"], amount=buy["qty"] * price)


def cash_scenario(plans, holdings, others, prices, drop: int, today: date, cash: Optional[int]) -> dict:
    rows = [cash_row(p, holdings.get(p["code"]) or {}, prices.get(p["code"]), drop, today,
                     other_strategy=p["code"] in others)
            for p in plans if p.get("status") != "DONE" and (p.get("fills") or p.get("status") == "ACTIVE")]
    total = sum(r["amount"] for r in rows)
    complete = not any(r["incomplete"] for r in rows)
    return {"drop": drop, "rows": rows, "total": total, "complete": complete,
            "remaining": cash - total if cash is not None and complete else None}
