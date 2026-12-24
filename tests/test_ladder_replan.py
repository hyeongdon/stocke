import asyncio
from copy import deepcopy
from datetime import date

import pytest

import managers.rsi_ladder_scheduler as scheduler
import utils.rsi_ladder as ladder
from utils.ladder_cash import cash_row
from utils.ladder_replan import projection, propose, revision


@pytest.fixture
def active(tmp_path, monkeypatch):
    store = ladder.LadderStore(tmp_path / "plans.json")
    monkeypatch.setattr(ladder, "_STORE", store)
    monkeypatch.setattr(scheduler, "_account_mode", lambda: "mock")
    plan = store.create_plan(code="123456", name="테스트", budget=10_000_000,
                             profile={"step_pct": 5, "max_steps": 5, "first_boost": True,
                                      "first_boost_pct": 50})
    plan.update(status="ACTIVE", account_mode="mock", fills=[{"price": 50_000, "qty": 100, "step": 1}])
    store.save()
    pos = {"id": 2, "avg": 50_000, "qty": 100}
    sch = scheduler.RsiLadderScheduler()
    sch._holdings = lambda: ({"123456": pos}, {})
    return sch, plan, pos


def change(active, *, budget=3_600_000, gaps=(5, 7, 10), apply=False, expected=None):
    sch, plan, pos = active
    return asyncio.run(sch.replan(plan["id"], remaining_budget=budget, gaps=list(gaps),
                                  expected_revision=expected or revision(plan, pos), apply=apply))


def test_preview_save_and_later_fill_use_the_same_schedule(active):
    _, p, pos = active
    store = ladder.get_ladder_store()
    original = deepcopy(store.data)
    preview = change(active)
    assert not preview["error"] and store.data == original
    assert preview["before"]["remaining_budget"] == 5_000_000
    assert [r["price"] for r in preview["after"]["rows"]] == [47_500, 44_150, 39_700]
    assert [r["qty"] for r in preview["after"]["rows"]] == [25, 27, 30]
    assert preview["after"]["amount"] == 3_570_550
    assert preview["after"]["avg"] == round(8_570_550 / 182, 2)
    result = change(active, apply=True)
    assert result["after"] == preview["after"]
    assert p["budget"] == 8_600_000 and p["profile"]["max_steps"] == 4
    assert p["fills"] == original["plans"][p["id"]]["fills"]
    assert ladder.LadderStore(store.path).get(p["id"]) == p
    assert store.data["events"][-1]["kind"] == "REPLAN"
    assert ladder.plan_step_amounts(p) == [5_000_000, 1_200_000, 1_200_000, 1_200_000]
    assert ladder.step_qty(p, 40_000, 2) == 30
    # 2차 체결가가 예상과 다르면 3차는 실제 체결가의 -7%에서 발동한다.
    p["fills"].append({"step": 2, "price": 45_000, "qty": 26})
    pos.update(qty=126, avg=48_968)
    assert ladder.plan_trigger(p) == 41_850
    today = date(2026, 12, 24)
    assert not ladder.evaluate_add_buy(p, price=41_900, today=today)["buy"]
    assert ladder.evaluate_add_buy(p, price=41_850, today=today)["buy"]["qty"] == 28
    row = cash_row(p, pos, 41_850, 0, today)
    assert row["trigger"] == row["price"] == 41_850 and row["amount"] == 41_850 * 28
    daily = ladder.judge_plan(p, price=41_850, hold=126, avg=48_968, bars=[{"close": 45_000}] * 65,
                              weekly_bars=None, today=today)
    assert daily["buy"]["step"] == 3 and daily["buy"]["qty"] == 28
    change(active, budget=1_000_000, gaps=[12], apply=True)
    assert p["step_gaps"] == [5, 12]
    assert p["step_budgets"] == [5_000_000, 1_200_000, 1_000_000]
    assert ladder.plan_trigger(p) == 39_600


def test_projection_uses_remaining_position_not_historical_quantity(active):
    _, plan, pos = active
    pos.update(qty=30, avg=50_000)
    plan.update(sells=[{"qty": 70}], add_buy_paused=True, buy_block={"kind": "no_cash"},
                last_buy_date="2026-12-24", sell_flags={"L1": True}, armed=True,
                sell_ladder={"enabled": True, "stop_loss_price": 48_000,
                             "levels": [{"price": 60_000, "pct": 100}]})
    saved = deepcopy(plan)
    row = change(active, apply=True)["after"]["rows"][0]
    assert row["avg"] == round((30 * 50_000 + 25 * 47_500) / 55, 2)
    assert row["stop_conflict"]
    for key in ("sells", "fills", "add_buy_paused", "buy_block", "last_buy_date", "sell_flags", "armed", "sell_ladder"):
        assert plan[key] == saved[key]


def test_gap_only_preserves_allocation_and_historical_remainder(active):
    _, p, pos = active
    p["profile"].update(alloc_mode="grow", alloc_ratio=1.3)
    p["fills"][0]["qty"] = 99
    existing = ladder.plan_step_amounts(p)
    proposal = propose(p, sum(existing[1:]), [3, 4, 5, 6])
    assert proposal["step_budgets"] == existing and proposal["budget"] == p["budget"]
    changed = propose(p, 1_000_000, [4, 6])
    amounts = changed["step_budgets"]
    assert amounts[1] < amounts[2] and sum(amounts[1:]) == 1_000_000
    assert projection({**p, **changed}, pos)["rows"][0]["price"] == 48_000


@pytest.mark.parametrize("update", [
    {"pending_buy": {"step": 2}}, {"pending_sell": {"status": "HOLD"}},
    {"status": "DONE"}, {"status": "PAUSED"}, {"status": "FULL"}, {"status": "EXITING"},
    {"account_mode": "real"},
])
def test_read_only_states_reject_changes(active, update):
    _, p, _ = active
    p.update(update)
    before = deepcopy(p)
    with pytest.raises(scheduler.LadderError):
        change(active, apply=True)
    assert p == before


@pytest.mark.parametrize("gaps", [[], [0], [51], [float("nan")], [1] * 20])
def test_invalid_gaps_cannot_change_orders(active, gaps):
    with pytest.raises(scheduler.LadderError):
        change(active, gaps=gaps, apply=True)


def test_zero_quantity_and_stale_saves_rejected(active):
    _, plan, pos = active
    assert "0주" in change(active, budget=1)["error"]
    with pytest.raises(scheduler.LadderError, match="0주"):
        change(active, budget=1, apply=True)
    key = revision(plan, pos)
    pos["qty"] -= 1
    with pytest.raises(scheduler.LadderError, match="변경"):
        change(active, apply=True, expected=key)
    pos["qty"] += 1
    plan["fills"][0]["price"] = 49_900
    with pytest.raises(scheduler.LadderError, match="변경"):
        change(active, apply=True, expected=key)
    key = revision(plan, pos)
    change(active, apply=True, expected=key)
    with pytest.raises(scheduler.LadderError, match="변경"):
        change(active, apply=True, expected=key)


def test_failed_persistence_rolls_back_in_memory(active, monkeypatch):
    store = ladder.get_ladder_store()
    before = deepcopy(store.data)

    def fail():
        raise OSError("disk")

    monkeypatch.setattr(store, "save", fail)
    with pytest.raises(scheduler.LadderError, match="저장"):
        change(active, apply=True)
    assert store.data == before
