import asyncio
from copy import deepcopy
from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import managers.rsi_ladder_scheduler as scheduler
import utils.rsi_ladder as ladder
from utils.ladder_cash import available_cash, cash_row, cash_scenario


TODAY = date(2026, 12, 24)
POS = {"qty": 10, "avg": 20_000}


def plan(code="A", last=20_000, budget=4_000_000, **kw):
    return dict(id=code, code=code, name=code, budget=budget, profile={"max_steps": 10, "step_pct": 5},
                status="ACTIVE", fills=[{"qty": 10, "price": last}], **kw)


def test_simulated_cash_matches_step_sizing_without_mutation():
    plans = [plan(), plan("B", 10_000, 3_000_000)]
    before = deepcopy(plans)
    prices = {"A": 19_400, "B": 9_800}
    holdings = {"A": POS, "B": {"avg": 10_000, "qty": 10}}
    result = cash_scenario(plans, holdings, {}, prices, 3, TODAY, 500_000)
    assert [(r["price"], r["qty"]) for r in result["rows"]] == [(18_810, 21), (9_500, 31)]
    assert result["total"] == 689_510 and result["remaining"] == -189_510
    assert plans == before
    plans[1]["add_buy_paused"] = True
    assert cash_scenario(plans, holdings, {}, prices, 3, TODAY, 500_000)["remaining"] == 104_990
    assert cash_scenario(plans, holdings, {}, prices, 2, TODAY, 500_000)["total"] == 0
    assert cash_scenario(plans, holdings, {"A": "legacy"}, prices, 3, TODAY, 500_000)["total"] == 0
    assert cash_scenario(plans, holdings, {}, {}, 3, TODAY, 500_000)["remaining"] is None
    assert cash_scenario(plans, holdings, {}, prices, 3, TODAY, None)["remaining"] is None


@pytest.mark.parametrize("fields", [
    {"pending_buy": {"step": 2}}, {"pending_sell": {"status": "HOLD"}},
    {"status": "FULL"}, {"status": "PAUSED"}, {"status": "EXITING"},
    {"last_buy_date": TODAY.isoformat()}, {"buy_block": {"kind": "no_cash"}},
    {"add_buy_paused": True}, {"trend_collapse": {"hits": ["60일 종가 신저가", "60일선 하락 가속"]}},
    {"budget": 100},
])
def test_excluded_steps(fields):
    p = plan()
    p.update(fields)
    row = cash_row(p, POS, 18_000, 10, TODAY)
    assert row["amount"] == 0 and row["reason"] and not row["incomplete"]


def test_paused_buy_preserves_intraday_and_daily_sell_priority():
    p = plan(sell_ladder={"enabled": True, "stop_loss_price": 19_000,
                          "levels": [{"price": 25_000, "pct": 100}]})
    before = deepcopy(p)
    row = cash_row(p, POS, 20_000, 5, TODAY)
    assert row["amount"] == 0 and "손절" in row["reason"] and p == before
    p["add_buy_paused"] = True
    bars = [{"close": 20_000}] * 65
    result = ladder.judge_plan(p, price=19_000, bars=bars, weekly_bars=None, hold=10, avg=20_000, today=TODAY)
    assert not result["buy"] and result["sells"][0]["qty"] == 10
    p["sell_ladder"] = {}
    assert not ladder.evaluate_add_buy(p, price=18_000, today=TODAY)["buy"]
    assert not ladder.judge_plan(p, price=18_000, bars=bars, weekly_bars=None,
                                 hold=10, avg=20_000, today=TODAY)["buy"]


def test_cash_applies_reserve_and_d2_once():
    settings = SimpleNamespace(cash_reserve_pct=10)
    assert available_cash({"entr": "+1,000", "d2_entra": 950}, settings) == 900
    assert available_cash({"entr": 1_000, "d2_entra": 800}, settings) == 800
    assert available_cash({"entr": 1_000, "d2_entra": -100}, settings) == 0
    for raw in (None, {}, {"entr": 100}, {"entr": 100, "d2_entra": "", "_error": "busy"},
                {"entr": 100, "d2_entra": 100, "_stale": True}):
        assert available_cash(raw, settings) is None


@pytest.fixture
def fixture_store(tmp_path, monkeypatch):
    store = ladder.LadderStore(tmp_path / "sandbox.json")
    store.data.update(enabled=True, plans={"A": plan()})
    store.save()
    monkeypatch.setattr(ladder, "_STORE", store)
    monkeypatch.setattr(scheduler, "_account_mode", lambda: "mock")
    monkeypatch.setattr(scheduler, "_load_settings", lambda: SimpleNamespace(is_enabled=True))
    monkeypatch.setattr(scheduler, "now_kst", lambda: datetime(2026, 12, 24, 10, 0))
    monkeypatch.setattr("utils.market_hours.is_krx_session", lambda now=None: True)
    monkeypatch.setattr(scheduler.RsiLadderScheduler, "_refresh_trend_collapse", AsyncMock())
    monkeypatch.setattr(scheduler.RsiLadderScheduler, "_collapse_snapshot", AsyncMock(return_value=None))
    return store


def test_pause_roundtrip_does_not_clear_independent_blocks(fixture_store):
    sch = scheduler.RsiLadderScheduler()
    p = fixture_store.get("A")
    p.update(buy_block={"kind": "no_cash"}, pending_buy={"step": 2}, last_buy_date="2026-12-24")
    result = asyncio.run(sch.set_add_buy_paused("A", True))
    assert result == {"paused": True, "pending_buy": True}
    assert ladder.LadderStore(fixture_store.path).get("A")["add_buy_paused"]
    asyncio.run(sch.set_add_buy_paused("A", False))
    assert p["buy_block"] and p["pending_buy"] and p["last_buy_date"] == "2026-12-24"
    asyncio.run(sch.set_add_buy_paused("A", True))
    sch.pause("A")
    sch.resume("A")
    assert p["add_buy_paused"] and p["status"] == "ACTIVE"


def test_price_watch_keeps_sell_but_no_automatic_buy(fixture_store):
    sch = scheduler.RsiLadderScheduler()
    p = fixture_store.get("A")
    p["add_buy_paused"] = True
    sch._price = AsyncMock(return_value=18_000)
    sch._holdings = lambda: ({"A": POS}, {})
    sch._submit_buy = AsyncMock()
    assert not asyncio.run(sch.run_price_watch())[0]["buy"]
    sch._submit_buy.assert_not_called()
    p["sell_ladder"] = {"enabled": True, "stop_loss_price": 19_000,
                        "levels": [{"price": 25_000, "pct": 100}]}
    sch._queue_sell = lambda *args, **kwargs: None
    assert asyncio.run(sch.run_price_watch())[0]["sells"][0]["qty"] == 10


def test_alert_opt_in_once_per_mode_and_day(fixture_store, monkeypatch):
    sch = scheduler.RsiLadderScheduler()
    sch._price = AsyncMock(return_value=19_400)
    sch._cash_balance = AsyncMock(return_value=300_000)
    sch._holdings = lambda: ({"A": POS}, {})
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(scheduler, "_send_telegram", send)
    day = TODAY.isoformat()
    assert not sch._alert_due("mock", day)
    with pytest.raises(scheduler.LadderError):
        sch.set_cash_alert(True, "real")
    sch.set_cash_alert(True, "mock")
    assert not sch._alert_due("real", day)
    sch._cash_balance.return_value = None
    asyncio.run(sch._check_cash_alert("mock", day))
    send.assert_not_called()
    sch._cash_balance.return_value = 300_000
    asyncio.run(sch._check_cash_alert("mock", day))
    asyncio.run(sch._check_cash_alert("mock", day))
    send.assert_awaited_once()
    assert "95,010원" in send.await_args.args[0]
    assert not sch._alert_due("mock", day)
    assert sch._alert_due("mock", "2026-12-28")
    assert ladder.LadderStore(fixture_store.path).data["cash_alerts"]["mock"]["sent_date"] == day


def test_after_close_resets_day_limit_uses_only_settled_close(fixture_store, monkeypatch):
    sch = scheduler.RsiLadderScheduler()
    fixture_store.get("A")["last_buy_date"] = TODAY.isoformat()
    monkeypatch.setattr(scheduler, "now_kst", lambda: datetime(2026, 12, 24, 18))
    monkeypatch.setattr("utils.market_hours.is_krx_session", lambda now=None: False)
    monkeypatch.setattr("utils.market_hours.daily_bar_settled_date", lambda now=None: TODAY)
    sch._holdings = lambda: ({"A": POS}, {})
    sch._cash_balance = AsyncMock(return_value=500_000)
    sch._bar_entry = lambda *_: ([{"date": TODAY, "close": 19_400}], True)
    data = asyncio.run(sch.cash_check())
    assert data["next_day"] and data["scenarios"][2]["total"] == 395_010
    sch._bar_entry = lambda *_: ([{"date": date(2026, 12, 23), "close": 19_400}], True)
    assert asyncio.run(sch.cash_check())["scenarios"][2]["remaining"] is None
