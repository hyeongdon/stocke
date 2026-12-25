"""체결 이력을 건드리지 않고 다음 차수부터 적용할 배정액과 가격을 계산한다."""
import hashlib
import json
from typing import List, Optional

from utils.ladder_confirmation import normalize_rules, step_rule
from utils.rsi_ladder import (
    auto_fills, confirmation_cap, last_fill_price, merge_profile, next_trigger, normalize_sell_ladder,
    plan_step_amounts, plan_step_gaps, step_amounts,
)


def revision(plan: dict, pos: dict) -> str:
    # 호가·최고수익률 등 시시각각 바뀌는 값은 편집의 기준이 아니다.
    keys = ("id", "account_mode", "status", "budget", "profile", "step_budgets", "step_gaps",
            "add_buy_paused", "buy_block", "trend_collapse", "last_buy_date", "sell_ladder", "sell_flags", "sells")
    basis = {key: plan.get(key) for key in keys}
    basis["fills"] = [(f.get("fill_id"), f.get("price"), f.get("qty"), f.get("extra"))
                      for f in plan.get("fills") or []]
    basis["holding"] = (pos.get("id"), pos.get("qty"), pos.get("avg"))
    return hashlib.sha256(json.dumps(basis, sort_keys=True, default=str).encode()).hexdigest()


def propose(plan: dict, remaining_budget: int, gaps: List[float], rules: Optional[list] = None) -> dict:
    """차수별 예산/간격은 전체 인덱스로 유지한다. 1차 가중치는 다시 적용하지 않는다."""
    filled = len(auto_fills(plan))
    if not filled or not last_fill_price(plan) or plan.get("status") != "ACTIVE":
        raise ValueError("체결 이력이 있는 감시 중인 계획만 변경할 수 있습니다.")
    if not 1 <= len(gaps) <= 20 - filled:
        raise ValueError("남은 차수는 1개 이상, 체결 포함 최대 20차까지 가능합니다.")
    if any(not 0.5 <= gap <= 50 for gap in gaps):
        raise ValueError("하락 간격은 0.5~50%로 입력하세요.")
    if not 0 < remaining_budget <= 10**12:
        raise ValueError("남은 예산은 1원 이상 1조원 이하로 입력하세요.")

    prof = merge_profile(plan.get("profile"))
    existing = normalize_rules(prof["add_rules"], prof["max_steps"] - 1)
    if rules is None:
        rules = (existing[filled - 1:] + normalize_rules(None, len(gaps)))[:len(gaps)]
    new_rules = existing[:filled - 1] + normalize_rules(rules, len(gaps))
    amounts = plan_step_amounts(plan)
    tail = amounts[filled:]
    same_budget = sum(tail) == remaining_budget
    if len(tail) != len(gaps) or not same_budget:
        tail = step_amounts(remaining_budget, len(gaps), prof["alloc_mode"], prof["alloc_ratio"])
    spent = sum(f["price"] * f["qty"] for f in plan["fills"])
    return {
        "profile": {**plan["profile"], "max_steps": filled + len(gaps), "step_pct": gaps[0],
                    "add_rules": new_rules},
        # 간격만 바꿀 때 과거 정수 수량 내림으로 남았던 잔액을 새 차수에 더하지 않는다.
        "budget": plan["budget"] if same_budget else spent + remaining_budget,
        "step_budgets": amounts[:filled] + tail,
        "step_gaps": plan_step_gaps(plan)[:filled - 1] + gaps,
    }


def projection(plan: dict, pos: dict) -> dict:
    """남은 차수가 모두 기준가에서 체결된다는 가정. 부분매도 전의 원가가 아닌 현 보유분 기준."""
    filled = len(auto_fills(plan))
    amounts = plan_step_amounts(plan)[filled:]
    gaps = plan_step_gaps(plan)[filled - 1:]
    price = last_fill_price(plan)
    qty = pos["qty"]
    cost = qty * pos["avg"]
    initial_cost = cost
    sl = normalize_sell_ladder(plan.get("sell_ladder"))
    stop = sl["stop_loss_price"] if sl["enabled"] else 0
    rows = []
    for step, (budget, gap) in enumerate(zip(amounts, gaps), filled + 1):
        price = next_trigger(price, gap)
        rule = step_rule(plan, step)
        cap = confirmation_cap(price, rule) if "cap_pct" in rule else None
        buy = budget // price if price else 0
        conflict = (0 < stop < cost / qty and price <= stop
                    and not (plan.get("sell_flags") or {}).get(f"SL:P{stop}"))
        qty += buy
        cost += buy * price
        rows.append({"step": step, "gap": gap, "price": price, "budget": budget, "qty": buy,
                     "rule": rule, "cap": cap,
                     "amount": buy * price, "avg": round(cost / qty, 2), "stop_conflict": conflict})
    return {"rows": rows, "remaining_budget": sum(amounts), "amount": cost - initial_cost,
            "avg": round(cost / qty, 2), "qty": qty, "budget": plan["budget"]}
