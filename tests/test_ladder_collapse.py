"""추세 붕괴 시 실제 추가매수 보류·매도 유지·텔레그램. 시세와 주문은 테스트 대역."""
import asyncio
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import managers.rsi_ladder_scheduler as scheduler
import utils.rsi_ladder as ladder
from utils.ladder_collapse import collapse_active, collapse_hits, collapse_risks, collapse_state


TODAY = date(2026, 12, 24)
POS = {"qty": 10, "avg": 20_000}


def bars(*, collapse=False):
    rows = [{"date": TODAY - timedelta(days=i), "open": 20000, "close": 20000,
             "low": 19900, "high": 20100, "volume": 1000} for i in range(130, 0, -1)]
    if collapse:
        rows[-1].update(open=21000, high=21000, low=18000, close=18000, volume=4000)
    return rows


def history():
    return [{"date": b["date"].strftime("%Y%m%d"), "foreign_net": 10, "institution_net": 10}
            for b in bars()[-3:]]


@pytest.fixture
def live(tmp_path, monkeypatch):
    store = ladder.LadderStore(tmp_path / "collapse.json")
    plan = dict(id="A", code="123456", name="TEST", budget=4_000_000,
                profile={"max_steps": 10, "step_pct": 5}, status="ACTIVE",
                fills=[{"qty": 10, "price": 20_000}], trend_collapse=None)
    store.data.update(enabled=True, plans={"A": plan})
    store.save()
    monkeypatch.setattr(ladder, "_STORE", store)
    monkeypatch.setattr(scheduler, "_account_mode", lambda: "mock")
    monkeypatch.setattr(scheduler, "_load_settings", lambda: SimpleNamespace(is_enabled=True))
    monkeypatch.setattr(scheduler, "now_kst", lambda: datetime(2026, 12, 24, 10, 0))
    monkeypatch.setattr("utils.market_hours.is_krx_session", lambda now=None: True)
    monkeypatch.setattr("utils.market_hours.daily_bar_settled_date",
                        lambda now=None: None if now and getattr(now, "hour", 10) == 10 else TODAY)
    monkeypatch.setattr(scheduler.RsiLadderScheduler, "_cash_balance", AsyncMock(return_value=10_000_000))
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(scheduler, "_send_telegram", send)
    sch = scheduler.RsiLadderScheduler()
    sch._holdings = lambda: ({"123456": POS}, {})
    sch._price = AsyncMock(return_value=18_000)
    sch._investor_rows = AsyncMock(return_value=history())
    return store, sch, send


def test_collapse_hits_need_two_confirmed_signals():
    risks = collapse_risks(bars(collapse=True), history())
    assert "60일 종가 신저가" in collapse_hits(risks)
    assert "거래량 3배·5% 이상 음봉" in collapse_hits(risks)
    assert len(collapse_hits(risks)) >= 2
    assert collapse_hits(collapse_risks(bars(), history())) == []


def test_watch_blocks_add_buy_keeps_sell_and_alerts_once(live):
    store, sch, send = live
    sch._bars = AsyncMock(return_value=bars(collapse=True))
    sch._submit_buy = AsyncMock(return_value=(True, "ok"))
    rows = asyncio.run(sch.run_price_watch())
    plan = store.get("A")
    assert plan["trend_collapse"]["hits"]
    assert not rows[0].get("buy")
    sch._submit_buy.assert_not_called()
    send.assert_awaited()
    assert "추세 붕괴" in send.await_args.args[0]
    send.reset_mock()
    asyncio.run(sch.run_price_watch())
    send.assert_not_called()

    plan["sell_ladder"] = {"enabled": True, "stop_loss_price": 19_000,
                           "levels": [{"price": 25_000, "pct": 100}]}
    sch._queue_sell = lambda *args, **kwargs: None
    sold = asyncio.run(sch.run_price_watch())
    assert sold[0]["sells"][0]["qty"] == 10


def test_watch_resumes_after_collapse_clears(live):
    store, sch, send = live
    store.get("A")["trend_collapse"] = {"hits": ["60일 종가 신저가", "거래량 3배·5% 이상 음봉"]}
    sch._bars = AsyncMock(return_value=bars())
    sch._submit_buy = AsyncMock(return_value=(True, "ok"))
    rows = asyncio.run(sch.run_price_watch())
    assert store.get("A")["trend_collapse"] is None
    assert rows[0]["buy"]
    sch._submit_buy.assert_awaited()
    assert "추세 회복" in send.await_args.args[0]


def test_manual_extra_buy_still_allowed_during_collapse(live):
    store, sch, _ = live
    store.get("A")["trend_collapse"] = {"hits": ["60일 종가 신저가", "60일선 하락 가속"]}
    fail_auto = asyncio.run(sch._submit_buy(store.get("A"), step=2, qty=1, price=18000,
                                            reason="자동", extra=False))
    assert fail_auto[0] is False and "추세 붕괴" in fail_auto[1]


def test_pending_sell_still_refreshes_collapse(live):
    store, sch, send = live
    store.get("A")["pending_sell"] = {"status": "QUEUED", "qty": 10}
    sch._bars = AsyncMock(return_value=bars(collapse=True))
    asyncio.run(sch.run_price_watch())
    assert collapse_active(store.get("A"))
    send.assert_awaited()


def test_sold_plan_clears_collapse_without_recovery_alert(live):
    store, sch, send = live
    store.get("A")["trend_collapse"] = {"hits": ["60일 종가 신저가", "거래량 3배·5% 이상 음봉"]}
    sch._holdings = lambda: ({}, {})
    asyncio.run(sch.run_price_watch())
    assert store.get("A")["trend_collapse"] is None
    assert not any("추세 회복" in (call.args[0] if call.args else "") for call in send.await_args_list)


def test_short_bars_keep_previous_collapse():
    prev = {"hits": ["60일 종가 신저가", "60일선 하락 가속"], "at": "2026-12-24T10:00:00"}
    assert collapse_state(bars()[:10], history(), prev) == prev
    assert collapse_state(bars(), history(), prev) is None


def test_investor_failure_is_not_cached(live, monkeypatch):
    _, sch, _ = live
    calls = {"n": 0}

    class FakeApi:
        async def get_stock_institution_foreign_history(self, code, days=5):
            calls["n"] += 1
            if calls["n"] == 1:
                return {"success": False}
            return {"success": True, "rows": history()}

    monkeypatch.setattr("api.kiwoom_api.kiwoom_api", FakeApi())
    sch._investor_rows = scheduler.RsiLadderScheduler._investor_rows.__get__(sch)
    assert asyncio.run(sch._investor_rows("123456")) == []
    assert asyncio.run(sch._investor_rows("123456")) == history()
    assert calls["n"] == 2
