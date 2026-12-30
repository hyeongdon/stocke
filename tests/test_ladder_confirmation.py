"""차수별 확인 매수: 시세·주문·알림은 모두 테스트 대역을 사용한다."""
import asyncio
from copy import deepcopy
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import managers.buy_fill as orders
import managers.rsi_ladder_scheduler as scheduler
import utils.rsi_ladder as ladder
from utils.datetime_kst import KST
from utils.ladder_cash import cash_row
from utils.ladder_confirmation import normalize_rules
from utils.ladder_replan import revision


TODAY = date(2026, 12, 24)
NOW = datetime(2026, 12, 24, 11, tzinfo=KST)


@pytest.fixture
def active(tmp_path, monkeypatch):
    store = ladder.LadderStore(tmp_path / "test.json")
    monkeypatch.setattr(ladder, "_STORE", store)
    monkeypatch.setattr(scheduler, "_account_mode", lambda: "mock")
    monkeypatch.setattr(scheduler, "now_kst", lambda: NOW)
    monkeypatch.setattr(scheduler, "_utc_naive", lambda: datetime(2026, 12, 24, 2))
    monkeypatch.setattr(scheduler, "_send_telegram", AsyncMock())
    monkeypatch.setattr(scheduler, "_log", Mock())
    plan = store.create_plan(code="123456", name="TEST", budget=10_000_000, profile={
        "step_pct": 10, "max_steps": 3, "first_boost": True, "first_boost_pct": 50,
        "add_rules": [{"mode": "rebound", "rebound_pct": 2}, {"mode": "instant"}],
    })
    plan.update(status="ACTIVE", account_mode="mock", fills=[{"step": 1, "price": 50000, "qty": 100}])
    store.set_enabled(True)
    sch = scheduler.RsiLadderScheduler()
    pos = {"id": 1, "qty": 100, "avg": 50000}
    sch._holdings = lambda: ({plan["code"]: pos}, {})
    sch._refresh_trend_collapse = AsyncMock()
    sch._collapse_snapshot = AsyncMock(return_value=None)
    sch._cash_balance = AsyncMock(return_value=10_000_000)
    return plan, sch, pos


def observe(p, price, bars=()):
    result = ladder.evaluate_add_buy(p, price=price, today=TODAY, bars=bars)
    if "add_watch" in result:
        p["add_watch"] = result["add_watch"]
    return result["buy"]


def history(close=40000):
    return [{"date": TODAY - timedelta(days=i), "close": close, "high": close + 100}
            for i in range(70, 0, -1)]


def test_rebound_exact_target_and_cap_reset(active):
    p, _, pos = active
    assert not observe(p, 45050) and not p.get("add_watch")
    for price in (45000, 43000, 40000, 40750):
        assert not observe(p, price)
    assert p["add_watch"]["target"] == 40800
    original = deepcopy(p)
    assert cash_row(p, pos, 40800, 0, TODAY)["conditional"]
    daily = ladder.judge_plan(p, hold=100, avg=50000, today=TODAY, price=40800,
                              bars=history(), weekly_bars=None)
    assert p == original and daily["buy"]["cap"] == 45000
    assert observe(p, 40800) == daily["buy"]
    assert not observe(p, 45050) and not p["add_watch"]
    assert not observe(p, 44000) and p["add_watch"]["low"] == 44000
    p["profile"]["add_rules"][0]["cap_pct"] = 2
    assert not observe(p, 45100) and not p["add_watch"]
    assert not observe(p, 45000)
    assert observe(p, 45900)["cap"] == 45900


@pytest.mark.parametrize("mode", ["ma5", "ma10", "ma20", "prev_high"])
def test_cross_requires_lower_observation_and_previous_trading_day(active, mode):
    p, _, _ = active
    p["profile"]["add_rules"][0] = {"mode": mode}
    bars = history()
    assert not observe(p, 42000, bars)
    assert not observe(p, 43000, bars)
    assert not observe(p, 39000, bars[:-1])
    assert not observe(p, 41000, bars)
    assert not observe(p, 40000, bars)
    bars.append({"date": TODAY, "close": 90000, "high": 90000})
    assert observe(p, 40150, bars)["step"] == 2


def test_rsi_recovers_from_below_30(active):
    p, _, _ = active
    p["profile"]["add_rules"][0] = {"mode": "rsi30"}
    bars = history()
    for i, bar in enumerate(reversed(bars)):
        bar["close"] += i * 100
    assert not observe(p, 39000, bars)
    assert not observe(p, 40500, bars)
    assert observe(p, 41000, bars)


@pytest.mark.parametrize("rule", [{"mode": "bad"}, {"mode": "rebound", "rebound_pct": 0},
                                  {"mode": "ma5", "cap_pct": 10.1}, {"mode": "rsi30", "cap_pct": True},
                                  {"mode": "rebound", "rebound_pct": 2.001}])
def test_invalid_rule_never_becomes_market_order(active, rule):
    with pytest.raises(ValueError):
        normalize_rules([rule], 1)
    p, _, _ = active
    p["profile"]["add_rules"][0] = rule
    assert not observe(p, 40000)
    with pytest.raises(ValueError):
        normalize_rules([], 1)
    p["profile"].pop("add_rules")
    assert "cap" not in observe(p, 45000)


@pytest.mark.parametrize("state", [{"pending_buy": {"qty": 2}}, {"pending_sell": {"qty": 2}},
                                   {"add_buy_paused": True}, {"last_buy_date": TODAY.isoformat()},
                                   {"buy_block": {"kind": "no_cash"}}, {"status": "PAUSED"},
                                   {"trend_collapse": {"hits": ["60일 종가 신저가", "60일선 하락 가속"]}}])
def test_confirmation_respects_existing_locks(active, state):
    p, _, _ = active
    observe(p, 40000)
    p.update(state)
    assert not observe(p, 40800)


def test_sell_takes_priority(active):
    p, _, _ = active
    observe(p, 40000)
    p["sell_ladder"] = {"enabled": True, "stop_loss_price": 41000,
                        "levels": [{"type": "price", "price": 55000, "pct": 100}]}
    result = ladder.judge_plan(p, price=40800, hold=100, avg=50000, bars=history(),
                               weekly_bars=None, today=TODAY)
    assert not result["buy"] and result["sells"] == [{"rule": "SL:P41000", "qty": 100}]


def test_watch_persistence_fresh_price_fast_loop_and_dry_run(active, monkeypatch):
    p, sch, _ = active
    store = ladder.get_ladder_store()
    sch._submit_buy = AsyncMock(return_value=(True, "test"))
    sch._price = AsyncMock(side_effect=[40000, None])
    assert asyncio.run(sch.run_price_watch()) == [] and not p.get("add_watch")
    sch._price = AsyncMock(return_value=40000)
    asyncio.run(sch.run_price_watch())
    assert ladder.LadderStore(store.path).get(p["id"])["add_watch"]["low"] == 40000
    sch._market_inputs = AsyncMock(return_value=(40800, history(), [], True))
    sch._price = AsyncMock(return_value=40800)
    original = deepcopy(store.data)
    result = asyncio.run(sch._run_judge("preview", True))
    assert result["results"][0]["buy"] and store.data == original
    sch._submit_buy.assert_not_awaited()
    other = {**p, "code": "654321", "add_watch": None}
    monkeypatch.setattr(sch, "my_plans", lambda **kw: [p, other])
    rows = asyncio.run(sch.run_price_watch(waiting_only=True))
    assert [r["code"] for r in rows] == ["123456"]
    assert sch._submit_buy.await_args.kwargs["cap"] == 45000


def test_change_only_future_rule_and_reset_watch(active):
    p, sch, pos = active
    observe(p, 40000)
    args = dict(remaining_budget=5000000, gaps=[10, 10], expected_revision=revision(p, pos),
                rules=[{"mode": "ma10", "cap_pct": 1}, {"mode": "instant"}])
    preview = asyncio.run(sch.replan(p["id"], **args))
    assert not preview["error"] and p["add_watch"]
    asyncio.run(sch.replan(p["id"], **args, apply=True))
    assert not p.get("add_watch") and not observe(p, 40000)
    assert p["profile"]["add_rules"][0]["mode"] == "ma10"


def test_unverified_fill_requires_explicit_unblock(active):
    p, sch, _ = active
    p["buy_block"] = {"kind": "check_fill"}
    sch.pause(p["id"])
    sch.resume(p["id"])
    with pytest.raises(scheduler.LadderError, match="대조"):
        asyncio.run(sch.manual_buy(p["id"]))
    assert p["buy_block"]["kind"] == "check_fill"
    sch.clear_buy_block(p["id"])
    assert not ladder.buy_block_of(p)


@pytest.fixture
def executor(active, monkeypatch):
    from managers.signal_manager import signal_manager

    p, sch, _ = active
    monkeypatch.setattr(scheduler, "_load_settings", lambda: SimpleNamespace(is_enabled=True))
    create = AsyncMock(return_value=(True, "test"))
    monkeypatch.setattr(signal_manager, "create_signal_detail", create)
    observe(p, 40000)
    sch._price = AsyncMock(return_value=40800)
    asyncio.run(sch.run_price_watch())
    meta = create.await_args.kwargs["additional_data"]
    assert not p.get("add_watch") and meta["ladder_fok_limit"] == p["pending_buy"]["fok_limit"]
    assert 40800 <= meta["ladder_fok_limit"] <= 45000
    assert meta["ladder_fok_limit"] * meta["suggested_qty"] <= ladder.step_budget(p, 2)
    signal = SimpleNamespace(id=1, stock_code=p["code"], stock_name="TEST", additional_data=meta)
    monkeypatch.setattr(orders, "now_kst", lambda: NOW)
    monkeypatch.setattr(orders, "buy_order_route", lambda *a, **kw: (0, "3", "KRX"))
    monkeypatch.setattr(orders, "notify_buy_async", AsyncMock())
    monkeypatch.setattr(orders, "log_activity", Mock())
    monkeypatch.setattr(orders.asyncio, "sleep", AsyncMock())
    ex = orders.BuyFillMixin()
    ex.auto_trade_settings = None
    ex.max_retry_attempts = 3
    ex.kiwoom_api = SimpleNamespace(place_buy_order=AsyncMock(return_value={"success": True, "order_id": "0012"}),
                                    get_executions=AsyncMock())
    ex._update_signal_status = AsyncMock()
    ex._add_to_existing_position = AsyncMock(return_value=object())
    ex._record_buy_fill = AsyncMock()
    return ex, signal


def test_fok_only_records_matching_full_fill(executor):
    ex, sig = executor
    api = ex.kiwoom_api
    row = dict(stk_cd="A123456", ord_no="12", cntr_qty="1", cntr_pric="40800")
    api.get_executions.return_value = {"success": True, "items": [
        row, {**row, "cntr_pric": "40900"}, {**row, "ord_no": "13"}, {**row, "stk_cd": "654321"}]}
    asyncio.run(ex._execute_buy_order_with_retry(sig, 40800, 2))
    api.place_buy_order.assert_awaited_once_with(stock_code="123456", quantity=2, order_type="20",
                                               price=sig.additional_data["ladder_fok_limit"], dmst_stex_tp="KRX")
    assert ex._record_buy_fill.await_args.args[2:6] == (40850, 2, "0012", True)


@pytest.mark.parametrize("case", ["partial", "overcap", "expired", "rejected", "missing", "unknown"])
def test_fok_no_market_retry_or_optimistic_fill(executor, case):
    ex, sig = executor
    api = ex.kiwoom_api
    row = dict(stk_cd="123456", ord_no="12", cntr_qty="1", cntr_pric="40800")
    api.get_executions.return_value = {"success": True, "items": [row]}
    if case == "expired":
        sig.additional_data["ladder_confirm_utc"] = "2026-12-24T01:57:00"
    if case == "rejected":
        api.place_buy_order.return_value = {"success": False, "error": "unsupported"}
    if case == "missing":
        api.place_buy_order.return_value = {"success": True}
    if case == "unknown":
        api.get_executions.side_effect = TimeoutError()
    asyncio.run(ex._execute_buy_order_with_retry(sig, 46000 if case == "overcap" else 40800, 2))
    assert api.place_buy_order.await_count == (0 if case in ("expired", "overcap") else 1)
    ex._record_buy_fill.assert_not_awaited()
    ex._add_to_existing_position.assert_not_awaited()
    assert ex._update_signal_status.await_args.args[1] == "FAILED"


@pytest.mark.parametrize("verified", [True, False])
def test_reconcile_requires_matching_signal_or_blocks(active, executor, monkeypatch, verified):
    import core.models as models

    p, sch, _ = active
    _, sig = executor
    sig.status, sig.failure_reason = ("FILLED", None) if verified else ("FAILED", "미확인")
    other = SimpleNamespace(id=10, signal_id=99, order_id="456", fill_type="ADD", price=40000, quantity=1)
    actual = SimpleNamespace(id=11, signal_id=sig.id, order_id="123", fill_type="ADD", price=40850, quantity=2)
    fills = Mock()
    fills.filter.return_value.order_by.return_value.all.return_value = [other, actual] if verified else [other]
    signals = Mock()
    signals.filter.return_value.order_by.return_value.first.return_value = sig
    db = Mock()
    db.query.side_effect = {models.PositionBuyFill: fills, models.PendingBuySignal: signals}.__getitem__
    monkeypatch.setattr(models, "get_db", lambda: iter([db]))
    monkeypatch.setattr(scheduler, "_utc_naive", lambda: datetime(2026, 12, 24, 2, 1))

    async def run():
        sch.reconcile()

    asyncio.run(run())
    assert not p.get("pending_buy")
    if verified:
        assert p["fills"][-1]["fill_id"] == 11 and p["fills"][-1]["exec_px"]
    else:
        assert len(p["fills"]) == 1 and p["buy_block"]["kind"] == "check_fill"
