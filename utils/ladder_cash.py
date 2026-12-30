"""매수사다리 장중 가격 감시 한 회차의 필요 현금 추정. 주문·계획 변경 없음."""
from datetime import date
from typing import Any, Dict, Iterable, List, Optional, Sequence

from utils.ladder_collapse import collapse_active, collapse_reason
from utils.ladder_confirmation import MODES, step_rule
from utils.rsi_ladder import (
    auto_fills, buy_block_of, evaluate_add_buy, evaluate_sell_ladder, last_fill_price,
    merge_profile, plan_trigger, sell_rule_label, step_budget, tick_floor,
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
    block = buy_block_of(plan)
    cash_wait = bool(block and str(block.get("kind")) == "no_cash")
    if block and not cash_wait:
        return dict(row, reason="매수 차단")
    probe = plan
    if cash_wait:
        # 차단 중에도 필요 현금을 합계에 넣는다. 당일 실패로 잠긴 날짜는 가정에서 뺀다.
        probe = {**plan, "buy_block": None, "last_buy_date": None}
    elif plan.get("last_buy_date") == today.isoformat():
        return dict(row, reason="오늘 이미 매수")
    if not hold or not avg or not last:
        return dict(row, reason="보유·체결 정보 확인 필요", incomplete=True)
    if not price:
        return dict(row, reason="시세 재조회 필요", incomplete=True)
    rule = step_rule(probe, step)
    mode = rule["mode"]
    if mode != "instant" and ((trigger and price <= trigger) or probe.get("add_watch")):
        # 한 시점의 가정가로는 미래 저점이나 지표 돌파를 확정할 수 없다.
        return dict(row, reason=MODES.get(mode, "설정 확인") + " 조건부 · 합계 제외", conditional=True)
    result = evaluate_add_buy(probe, price=price, today=today)
    buy = result["buy"]
    if not buy:
        return dict(row, reason=" · ".join(result["notes"]) or "기준가 미도달")
    reason = "예수금 부족 · 추가매수 대상" if cash_wait else "추가매수 대상"
    return dict(row, reason=reason, qty=buy["qty"], amount=buy["qty"] * price, cash_wait=cash_wait)


def cash_scenario(plans, holdings, others, prices, drop: int, today: date, cash: Optional[int]) -> dict:
    rows = [cash_row(p, holdings.get(p["code"]) or {}, prices.get(p["code"]), drop, today,
                     other_strategy=p["code"] in others)
            for p in plans if p.get("status") != "DONE" and (p.get("fills") or p.get("status") == "ACTIVE")]
    total = sum(r["amount"] for r in rows)
    complete = not any(r["incomplete"] for r in rows)
    return {"drop": drop, "rows": rows, "total": total, "complete": complete,
            "remaining": cash - total if cash is not None and complete else None}


def cash_wait_plan(plan: Optional[dict]) -> bool:
    block = buy_block_of(plan)
    return bool(block and str(block.get("kind")) == "no_cash")


def can_resume_cash_wait(plan: dict, cash: Optional[int], price: Optional[int]) -> bool:
    """예수금 부족 차단만, 다음 차수 1주 이상 살 수 있을 때 자동 해제 대상."""
    if cash is None or not price or int(price) <= 0 or int(cash) < int(price):
        return False
    if not cash_wait_plan(plan):
        return False
    if plan.get("status") != "ACTIVE" or plan.get("add_buy_paused") or collapse_active(plan):
        return False
    if plan.get("pending_buy") or plan.get("pending_sell"):
        return False
    return True


def reserve_eligible(plan: dict, today: date, *, other_strategy: bool = False) -> bool:
    if plan.get("status") != "ACTIVE" or other_strategy:
        return False
    if not plan.get("fills") or plan.get("pending_buy") or plan.get("pending_sell"):
        return False
    if plan.get("add_buy_paused") or collapse_active(plan):
        return False
    block = buy_block_of(plan)
    if block and str(block.get("kind")) != "no_cash":
        return False
    if plan.get("last_buy_date") == today.isoformat() and not cash_wait_plan(plan):
        return False
    step = len(auto_fills(plan)) + 1
    return step <= int(merge_profile(plan.get("profile"))["max_steps"])


def reserved_add_cash(plans: Iterable[dict], today: date, *, exclude_code: Optional[str] = None,
                      others: Optional[dict] = None) -> int:
    """ACTIVE 사다리의 다음 차수 배정액 합. 다른 전략 신규매수에서 빼 둔다."""
    others = others or {}
    total = 0
    skip = str(exclude_code or "")
    for plan in plans:
        if skip and str(plan.get("code") or "") == skip:
            continue
        if not reserve_eligible(plan, today, other_strategy=plan.get("code") in others):
            continue
        total += int(step_budget(plan, len(auto_fills(plan)) + 1) or 0)
    return max(0, total)


def load_reserved_add_cash(*, exclude_code: Optional[str] = None) -> int:
    try:
        from utils.datetime_kst import now_kst
        from utils.rsi_ladder import get_ladder_store

        store = get_ladder_store()
        if not store.enabled:
            return 0
        return reserved_add_cash(store.plans().values(), now_kst().date(), exclude_code=exclude_code)
    except Exception:
        return 0


def buy_drop_pct(price: int, trigger: Optional[int]) -> float:
    if not price or not trigger:
        return 0.0
    return (float(trigger) - float(price)) / float(trigger)


def allocate_cash_buys(candidates: Sequence[Dict[str, Any]], cash: Optional[int]) -> List[Dict[str, Any]]:
    """현금이 여러 사다리에 부족하면 더 많이 내려간 종목부터 한 종목씩 배정한다.

    cash 가 None 이면 잔고를 확정하지 못한 것이므로 후보를 그대로 통과시킨다.
    """
    rows = [dict(c) for c in candidates]
    if cash is None:
        for row in rows:
            row["allocated"] = True
        return rows
    ordered = sorted(
        rows,
        key=lambda r: (
            -buy_drop_pct(int(r.get("price") or 0), r.get("trigger")),
            int(r.get("step") or 0),
            str(r.get("created_at") or ""),
            str(r.get("code") or ""),
        ),
    )
    left = max(0, int(cash))
    for row in ordered:
        price = int(row.get("price") or 0)
        qty = int(row.get("qty") or 0)
        need = price * qty
        if price <= 0 or qty <= 0 or left < price:
            row["allocated"] = False
            row["alloc_qty"] = 0
            continue
        if left >= need:
            row["allocated"] = True
            row["alloc_qty"] = qty
            left -= need
            continue
        fit = left // price
        row["allocated"] = fit > 0
        row["alloc_qty"] = fit
        left -= fit * price
    return ordered
