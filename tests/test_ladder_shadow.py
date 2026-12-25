"""실제 계좌, 주문, 네트워크를 사용하지 않는 사다리 모의 비교."""
import asyncio
from copy import deepcopy
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from utils.ladder_collapse import collapse_hits
from utils.ladder_shadow import compare


TODAY = date(2026, 12, 24)


def sample():
    bars = [{"date": TODAY - timedelta(days=i), "open": 9500, "close": 9500,
             "low": 9450, "high": 9550, "volume": 1000} for i in range(130, 0, -1)]
    plan = {"code": "123456", "status": "ACTIVE", "budget": 3000000,
            "profile": {"max_steps": 3, "step_pct": 5},
            "fills": [{"step": 1, "price": 10000, "qty": 100}]}
    points = [{"date": b["date"].isoformat(), "close": 2000} for b in bars[-6:]]
    history = [{"date": b["date"].strftime("%Y%m%d"), "foreign_net": 12, "institution_net": 24}
               for b in bars[-3:]]
    return dict(plan=plan, bars=bars, price=9600, today=TODAY, live=True, hold=100,
                avg=10000, market="KOSDAQ", points=points, history=history, program_turn=True)


def test_gap_and_half_budget_are_independent_of_original_plan():
    args = sample()
    before = deepcopy(args)
    r = compare(**args)
    assert args == before
    assert r["trigger"] == 9500 and r["dynamic_trigger"] == 9700
    assert r["score"] == 70 and r["gap_pct"] == 3
    assert r["original"]["action"] == "hold"
    assert r["shadow"]["action"] == "buy" and r["shadow"]["qty"] == 500000 // 9600
    for b in args["bars"]:
        b.update(high=10500, low=8500)
    r = compare(**args)
    assert r["gap_pct"] == 12 and r["dynamic_trigger"] == 8800
    assert r["shadow"]["action"] == "hold"


def test_full_budget_and_incomplete_score():
    args = sample()
    args["bars"][-10]["close"] = 9400
    args["bars"][-1].update(close=9490, volume=800)
    r = compare(**args)
    assert r["score"] == 85 and r["shadow"]["qty"] == 1000000 // 9600
    args["history"][0]["institution_net"] = None
    r = compare(**args)
    assert r["shadow"]["action"] == "hold" and "자료 부족" in r["shadow"]["reason"]


def test_collapse_signals_are_listed_even_when_not_hit():
    r = compare(**sample())
    assert "60일선 하락 가속" in r["risks"]
    assert set(r["risks"]) == {
        "60일선 하락 가속", "5일 연속 120일선 하회", "60일 종가 신저가",
        "거래량 3배·5% 이상 음봉", "외국인·기관 3일 연속 순매도",
    }


def test_weak_or_misaligned_market_blocks_only_shadow():
    args = sample()
    args["price"] = 9400
    args["points"][-1]["close"] = 2100
    r = compare(**args)
    assert r["relative_pp"] == -5
    assert r["original"]["action"] == "buy" and "상대강도" in r["shadow"]["reason"]
    del args["points"][2]
    r = compare(**args)
    assert r["relative_pp"] is None and r["shadow"]["action"] == "hold"


def test_live_collapse_hold_is_visible_on_original_plan():
    args = sample()
    args["price"] = 9400
    args["plan"]["trend_collapse"] = {"hits": ["60일 종가 신저가", "60일선 하락 가속"]}
    r = compare(**args)
    assert r["original"]["action"] == "hold" and "추세 붕괴" in r["original"]["reason"]


def test_collapse_stops_add_but_not_exit():
    args = sample()
    args["price"] = 9100
    args["bars"][-1].update(open=9900, high=9900, low=9000, close=9100, volume=3000)
    r = compare(**args)
    assert len(collapse_hits(r["risks"])) >= 2 and "추세 붕괴" in r["shadow"]["reason"]
    args["plan"]["armed"] = True
    r = compare(**args)
    assert r["original"] == r["shadow"] and r["shadow"]["action"] == "sell"


@pytest.mark.parametrize("flag", [
    {"add_buy_paused": True}, {"pending_buy": {"id": 4}}, {"pending_sell": {"id": 5}},
    {"buy_block": {"kind": "no_cash"}}, {"last_buy_date": TODAY.isoformat()}, {"status": "FULL"},
])
def test_guards(flag):
    args = sample()
    args["plan"].update(flag)
    assert compare(**args)["shadow"]["action"] == "hold"


def test_existing_confirmation_required_and_watch_not_persisted():
    args = sample()
    args["price"] = 9400
    args["plan"]["profile"]["add_rules"] = [{"mode": "rebound", "rebound_pct": 2}, {"mode": "instant"}]
    r = compare(**args)
    assert "반등 확인" in r["shadow"]["reason"]
    assert "add_watch" not in args["plan"]


def test_rotation_distinguishes_lot_from_account_and_respects_sold_qty():
    args = sample()
    args["plan"]["fills"].append({"step": 2, "price": 8500, "qty": 50})
    args["plan"]["sells"] = [{"qty": 10}]
    args.update(hold=140, avg=9500, price=8930)
    r = compare(**args)
    c = r["rotation"]
    assert c["qty"] == 20 and c["target"] == 8930 and c["reserve"] == 178600
    assert c["lot_pnl"] == 8600 and c["account_pnl"] == -11400
    assert r["shadow"]["action"] == "sell" and r["original"]["action"] == "hold"
    args["plan"]["pending_buy"] = {"step": 3}
    assert compare(**args)["shadow"]["action"] == "hold"
    args["plan"]["sells"] = [{"qty": 50}]
    assert compare(**args)["rotation"] is None


def test_read_only_endpoint(monkeypatch):
    from core.routers import ladder
    from utils import datetime_kst

    args = sample()
    snapshot = deepcopy(args)
    now = datetime(2026, 12, 24, 11, tzinfo=datetime_kst.KST)
    monkeypatch.setattr(datetime_kst, "now_kst", lambda: now)
    scheduler = SimpleNamespace(
        _get_plan=lambda pid: args["plan"], _assert_state_consistent=Mock(),
        _holdings=lambda: ({"123456": {"qty": 100, "avg": 10000}}, {}),
        _bars=AsyncMock(return_value=args["bars"]), _price=AsyncMock(return_value=9600),
    )
    monkeypatch.setattr(ladder, "rsi_ladder_scheduler", scheduler)
    inputs = AsyncMock(return_value=("KOSDAQ", args["points"], args["history"], True))
    monkeypatch.setattr(ladder, "_shadow_inputs", inputs)
    result = asyncio.run(ladder.ladder_shadow("test"))
    assert result == compare(**args)
    assert args == snapshot
    scheduler._price = AsyncMock(side_effect=[9600, None])
    with pytest.raises(ladder.HTTPException) as exc:
        asyncio.run(ladder.ladder_shadow("test"))
    assert exc.value.status_code == 422 and inputs.await_count == 1
