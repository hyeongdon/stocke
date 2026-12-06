from datetime import date, timedelta

from utils.rsi_ladder import (
    LadderStore,
    bars_with_today,
    clear_buy_block,
    count_low_episodes,
    evaluate_add_buy,
    evaluate_entry,
    evaluate_exit,
    evaluate_price_entry,
    execution_avg_price,
    gc_state,
    is_no_cash_failure,
    judge_plan,
    ladder_preview,
    merge_profile,
    next_trigger,
    set_buy_block,
    step_amounts,
    step_budget,
    step_qty,
    tick_floor,
)


def _bars(closes, start=date(2025, 1, 6)):
    out = []
    d = start
    for c in closes:
        while d.weekday() >= 5:
            d += timedelta(days=1)
        out.append({"date": d, "open": c, "high": c, "low": c, "close": float(c), "volume": 1000.0})
        d += timedelta(days=1)
    return out


def _plan(**kw):
    p = {
        "id": "p1", "code": "005930", "name": "삼성전자", "budget": 10_000_000,
        "profile": merge_profile({}), "status": "ACTIVE", "fills": [], "sells": [],
        "sell_flags": {}, "armed": False, "base_qty": 0, "peak_pnl_pct": 0.0,
        "pending_buy": None, "pending_sell": None, "last_buy_date": None,
    }
    p.update(kw)
    return p


# ── 호가 · 트리거 ──

def test_tick_floor_bands():
    assert tick_floor(1999.9) == 1999
    assert tick_floor(4999) == 4995
    assert tick_floor(19999) == 19990
    assert tick_floor(49990) == 49950
    assert tick_floor(199_950) == 199_900
    assert tick_floor(499_999) == 499_500
    assert tick_floor(712_345) == 712_000


def test_next_trigger_is_minus_step_floored():
    assert next_trigger(70_000, 5) == 66_500
    assert next_trigger(20_500, 5) == 19_470  # 19475 → 10원 단위 내림


def test_step_qty_uses_budget_over_steps():
    p = _plan(budget=10_000_000)
    assert step_qty(p, 70_000) == 14  # 1,000,000 / 70,000


def test_grow_amounts_rise_and_sum_to_budget():
    amounts = step_amounts(10_000_000, 10, "grow", 1.2)
    assert sum(amounts) == 10_000_000
    assert amounts[0] < 1_000_000 < amounts[-1]
    assert all(amounts[i] < amounts[i + 1] for i in range(9))
    for i in range(8):
        assert 1.15 <= amounts[i + 1] / amounts[i] <= 1.25

    p = _plan(profile=merge_profile({"alloc_mode": "grow", "alloc_ratio": 1.2}))
    assert step_budget(p, 1) == amounts[0]
    assert step_qty(p, 70_000, step=10) > step_qty(p, 70_000, step=1)
    assert merge_profile({})["alloc_mode"] == "equal"
    assert merge_profile({"alloc_mode": "nope"})["alloc_mode"] == "equal"
    assert merge_profile({})["first_boost"] is False


def test_shrink_amounts_fall_and_sum_to_budget():
    amounts = step_amounts(10_000_000, 10, "shrink", 1.2)
    grown = step_amounts(10_000_000, 10, "grow", 1.2)
    assert sum(amounts) == 10_000_000
    assert amounts[0] > 1_000_000 > amounts[-1]
    assert all(amounts[i] > amounts[i + 1] for i in range(9))
    for i in range(8):
        assert 1.15 <= amounts[i] / amounts[i + 1] <= 1.25
    # grow의 뒤집힌 형태(잔여원 보정으로 끝자리만 소폭 차이)
    assert abs(amounts[0] - grown[-1]) <= 10
    assert abs(amounts[-1] - grown[0]) <= 10

    p = _plan(profile=merge_profile({"alloc_mode": "shrink", "alloc_ratio": 1.2}))
    assert step_budget(p, 1) == amounts[0]
    assert step_qty(p, 70_000, step=1) > step_qty(p, 70_000, step=10)
    assert merge_profile({"alloc_mode": "shrink"})["alloc_mode"] == "shrink"


def test_first_boost_takes_set_share_rest_stays_equal():
    amounts = step_amounts(10_000_000, 10, "equal", 1.2, first_boost=True, first_boost_pct=20)
    assert amounts[0] == 2_000_000
    assert amounts[1:] == [888_888] * 9
    assert sum(amounts) == 2_000_000 + 888_888 * 9
    plain = step_amounts(10_000_000, 10, "equal", 1.2, first_boost=False, first_boost_pct=20)
    assert plain == [1_000_000] * 10

    grown = step_amounts(10_000_000, 10, "grow", 1.2, first_boost=True, first_boost_pct=30)
    assert grown[0] == 3_000_000
    assert grown[1:] == step_amounts(7_000_000, 9, "grow", 1.2)
    assert sum(grown) == 10_000_000
    assert step_amounts(10_000_000, 1, "equal", first_boost=True, first_boost_pct=40) == [10_000_000]

    p = _plan(profile=merge_profile({"first_boost": True, "first_boost_pct": 200}))
    assert p["profile"]["first_boost_pct"] == 80.0
    assert step_budget(p, 1) == 8_000_000
    assert step_budget(p, 1) > step_budget(p, 2)


def test_ladder_preview_steps_down():
    rows = ladder_preview(10_000, 10_000_000, 5, 10)
    assert len(rows) == 10
    assert rows[1]["price"] == 9_500
    assert all(rows[i]["price"] < rows[i - 1]["price"] for i in range(1, 10))
    assert rows[-1]["avg"] < rows[0]["price"]


# ── 진입 ──

def test_low_episodes_need_recovery_above_reset():
    rsi = [40, 29, 31, 28, 36, 29, 40, 25, 36]
    res = count_low_episodes(rsi, 120, 30, 35)
    assert res["count"] == 3  # 29→(31,28 같은 에피소드)→36 종료, 29, 25


def test_gc_today_detected():
    falling = [200 - i for i in range(80)]
    rising = falling + [150 + i * 6 for i in range(30)]
    states = [gc_state(rising[: n], 3, 2.0)["state"] for n in range(85, len(rising) + 1)]
    assert "today" in states
    first = states.index("today")
    assert states[first + 1] == "recent"


def _gc_series():
    # 장기 하락(일봉 RSI 저점 반복) → 반등으로 20/60 GC
    closes = []
    px = 100.0
    for k in range(6):
        for _ in range(12):
            px *= 0.97
            closes.append(px)
        for _ in range(6):
            px *= 1.035
            closes.append(px)
    n = len(closes)
    for _ in range(200):
        bars = _bars(closes)
        if gc_state(closes, 3, 2.0)["state"] == "today":
            return bars
        px *= 1.03
        closes.append(px)
        assert len(closes) < n + 200
    raise AssertionError("GC 미발생")


def test_entry_ok_with_daily_lows_and_gc():
    bars = _gc_series()
    ent = evaluate_entry(bars, {"daily_low_count": 3})
    assert ent["g"]
    assert ent["low_count"] >= 3
    assert ent["ok"]


def test_entry_blocked_without_gc():
    closes = [100 * (0.99 ** i) for i in range(200)]
    ent = evaluate_entry(_bars(closes), {})
    assert not ent["g"]
    assert not ent["ok"]


def test_bars_with_today_replaces_today():
    bars = _bars([10, 11, 12])
    today = bars[-1]["date"]
    out = bars_with_today(bars, today, 99)
    assert len(out) == 3 and out[-1]["close"] == 99.0


# ── 추가 매수 ──

def _flat_bars(px, n=80):
    return _bars([px] * n)


def test_add_buy_at_trigger():
    p = _plan(fills=[{"step": 1, "price": 70_000, "qty": 14}])
    bars = _flat_bars(66_500)
    r = judge_plan(p, price=66_500, bars=bars, weekly_bars=None, hold=14, avg=70_000, today=date(2025, 6, 2))
    assert r["trigger"] == 66_500
    assert r["buy"]["step"] == 2 and r["buy"]["qty"] == 15


def test_no_add_buy_above_trigger():
    p = _plan(fills=[{"step": 1, "price": 70_000, "qty": 14}])
    r = judge_plan(p, price=66_600, bars=_flat_bars(66_600), weekly_bars=None, hold=14, avg=70_000,
                   today=date(2025, 6, 2))
    assert r["buy"] is None


def test_no_add_buy_twice_same_day():
    today = date(2025, 6, 2)
    p = _plan(fills=[{"step": 1, "price": 70_000, "qty": 14}], last_buy_date=today.isoformat())
    r = judge_plan(p, price=60_000, bars=_flat_bars(60_000), weekly_bars=None, hold=14, avg=70_000, today=today)
    assert r["buy"] is None


def test_intraday_add_buy_uses_price_only():
    today = date(2025, 6, 2)
    p = _plan(fills=[{"step": 1, "price": 70_000, "qty": 14}])
    assert evaluate_add_buy(p, price=66_600, today=today)["buy"] is None
    r = evaluate_add_buy(p, price=66_000, today=today)
    assert r["trigger"] == 66_500 and r["buy"]["step"] == 2
    p["last_buy_date"] = today.isoformat()
    assert evaluate_add_buy(p, price=60_000, today=today)["buy"] is None
    assert evaluate_add_buy(_plan(fills=p["fills"], pending_sell={"status": "QUEUED"}),
                            price=60_000, today=today)["buy"] is None


def test_no_cash_failure_detects_investable_zero():
    assert is_no_cash_failure("매수 가능 금액 없음 (예산 0원)")
    assert is_no_cash_failure("현금 보유 10% 적용 후 매수 가능 금액 부족 (가능 0원)")
    assert not is_no_cash_failure("2차 분할 예산 부족 (2차 예산 100원 < 1주 1,000원)")
    assert not is_no_cash_failure("계좌 정보 조회 실패")


def test_buy_block_stops_add_buy_and_price_entry():
    today = date(2025, 6, 2)
    p = _plan(fills=[{"step": 1, "price": 70_000, "qty": 14}])
    assert set_buy_block(p, kind="no_cash", reason="매수 가능 금액 없음 (예산 0원)", step=2)
    assert not set_buy_block(p, kind="no_cash", reason="매수 가능 금액 없음 (예산 0원)", step=2)
    r = evaluate_add_buy(p, price=60_000, today=today)
    assert r["buy"] is None
    assert any("매수 차단" in n for n in r["notes"])

    pe = evaluate_price_entry(
        _price_plan(50_000, buy_block={"kind": "no_cash", "reason": "매수 가능 금액 없음 (예산 0원)"}),
        price=40_000,
    )
    assert pe["buy"] is None
    assert clear_buy_block(p)
    assert evaluate_add_buy(p, price=60_000, today=today)["buy"]["step"] == 2


def _price_plan(target, **kw):
    kw.setdefault("status", "RSI_WAIT")
    return _plan(profile=merge_profile({"entry_mode": "price", "entry_price": target}), **kw)


def test_price_entry_buys_when_price_reaches_target():
    p = _price_plan(50_000)
    assert evaluate_price_entry(p, price=50_100)["buy"] is None
    r = evaluate_price_entry(p, price=49_900)
    assert r["target"] == 50_000
    assert r["buy"]["step"] == 1 and r["buy"]["qty"] == 1_000_000 // 49_900


def test_price_entry_skips_pending_and_other_modes():
    assert evaluate_price_entry(_price_plan(50_000, pending_buy={"step": 1}), price=40_000)["buy"] is None
    assert evaluate_price_entry(_plan(status="RSI_WAIT"), price=1)["buy"] is None
    assert evaluate_price_entry(_price_plan(50_000, status="ACTIVE"), price=40_000)["buy"] is None
    assert evaluate_price_entry(_price_plan(0), price=40_000)["buy"] is None


def test_judge_plan_uses_price_entry_in_price_mode():
    p = _price_plan(50_000)
    r = judge_plan(p, price=49_000, bars=_flat_bars(49_000), weekly_bars=None, hold=0, avg=0,
                   today=date(2025, 6, 2))
    assert r["buy"]["step"] == 1
    r = judge_plan(p, price=51_000, bars=_flat_bars(51_000), weekly_bars=None, hold=0, avg=0,
                   today=date(2025, 6, 2))
    assert r["buy"] is None


def test_merge_profile_keeps_price_mode():
    p = merge_profile({"entry_mode": "price", "entry_price": "52000"})
    assert p["entry_mode"] == "price" and p["entry_price"] == 52_000
    assert merge_profile({"entry_mode": "bogus"})["entry_mode"] == "auto"


def test_full_plan_does_not_buy():
    fills = [{"step": i, "price": 70_000, "qty": 1} for i in range(1, 11)]
    p = _plan(status="FULL", fills=fills)
    r = judge_plan(p, price=10_000, bars=_flat_bars(10_000), weekly_bars=None, hold=10, avg=70_000,
                   today=date(2025, 6, 2))
    assert r["buy"] is None


def test_extra_manual_fills_do_not_count_as_steps():
    fills = [{"step": i, "price": 70_000, "qty": 1} for i in range(1, 10)]
    fills.append({"step": 0, "price": 70_000, "qty": 1, "extra": True})
    p = _plan(fills=fills)
    r = judge_plan(p, price=60_000, bars=_flat_bars(60_000), weekly_bars=None, hold=10, avg=70_000,
                   today=date(2025, 6, 2))
    assert r["buy"]["step"] == 10


def test_execution_avg_price_weighted_by_order():
    rows = [
        {"ord_no": "0012345", "cntr_qty": "10", "cntr_pric": "+9,000"},
        {"ord_no": "0012345", "cntr_qty": "5", "cntr_pric": "9030"},
        {"ord_no": "0099999", "cntr_qty": "100", "cntr_pric": "1"},
        {"ord_no": "0012345", "cntr_qty": "0", "cntr_pric": "0"},
    ]
    assert execution_avg_price(rows, "12345") == 9_010
    assert execution_avg_price(rows, "777") is None
    assert execution_avg_price(rows, "") is None


def test_gap_down_fill_reanchors_next_trigger():
    p = _plan(fills=[{"step": 1, "price": 10_000, "qty": 100}, {"step": 2, "price": 8_800, "qty": 113}])
    r = judge_plan(p, price=8_400, bars=_flat_bars(8_400), weekly_bars=None, hold=213, avg=9_380,
                   today=date(2025, 6, 3))
    assert r["trigger"] == 8_360  # 9,500 이 아니라 실제 체결가 8,800 × 0.95
    assert r["buy"] is None


# ── 매도 ──

def test_no_sell_before_arm_even_in_profit_below_ma20():
    ma = {"ma10": 0, "ma15": 0, "ma20": 11_000, "ma60": 0}
    p = _plan()
    r = evaluate_exit(p, price=10_500, avg=10_000, hold=100, ma=ma)
    assert r["sells"] == []
    assert not r["armed"]
    r2 = evaluate_exit(p, price=9_500, avg=10_000, hold=100, ma=ma)
    assert r2["sells"] == []


def test_take_profit_hold_waits_three_minutes_then_queues():
    from datetime import datetime

    from utils.datetime_kst import KST
    from utils.rsi_ladder import cancel_sell_hold, confirm_sell_hold, release_sell_hold

    now = datetime(2026, 10, 31, 15, 5, tzinfo=KST)
    plan = _plan(status="EXITING", sell_flags={"S1": True}, pending_sell={
        "status": "HOLD", "rules": ["S1"], "qty": 50,
        "execute_at": "2026-10-31T15:08:00+09:00", "status_before": "ACTIVE",
    })
    assert release_sell_hold(plan, now) is False
    assert plan["pending_sell"]["status"] == "HOLD"
    assert release_sell_hold(plan, datetime(2026, 10, 31, 15, 8, tzinfo=KST)) is True
    assert plan["pending_sell"]["status"] == "QUEUED"


def test_cancel_take_profit_hold_restores_rule():
    from utils.rsi_ladder import cancel_sell_hold, confirm_sell_hold

    plan = _plan(status="EXITING", sell_flags={"S1": True}, pending_sell={
        "status": "HOLD", "rules": ["S1"], "qty": 50, "status_before": "ACTIVE",
    })
    assert confirm_sell_hold(_plan(pending_sell={"status": "QUEUED"})) is False
    assert cancel_sell_hold(plan) is True
    assert plan["pending_sell"] is None
    assert plan["sell_flags"] == {}
    assert plan["status"] == "ACTIVE"
    assert cancel_sell_hold(plan) is False


def test_arm_then_staged_take_profit():
    p = _plan(peak_pnl_pct=16.0)
    ma = {"ma10": 11_600, "ma15": 11_000, "ma20": 10_800}
    r = evaluate_exit(p, price=11_500, avg=10_000, hold=100, ma=ma)
    assert r["armed"]
    assert r["sells"] == [{"rule": "S1", "qty": 50}]
    assert r["base_qty"] == 100

    p2 = _plan(armed=True, base_qty=100, peak_pnl_pct=16.0, sell_flags=r["flags"])
    r2 = evaluate_exit(p2, price=10_900, avg=10_000, hold=50, ma=ma)
    assert r2["sells"] == [{"rule": "S2", "qty": 25}]

    p3 = _plan(armed=True, base_qty=100, peak_pnl_pct=16.0, sell_flags=r2["flags"])
    r3 = evaluate_exit(p3, price=10_700, avg=10_000, hold=25, ma=ma)
    assert r3["sells"] == [{"rule": "S3", "qty": 25}]


def test_gap_down_fires_all_stages_same_day():
    p = _plan(armed=True, peak_pnl_pct=20.0)
    ma = {"ma10": 12_000, "ma15": 11_800, "ma20": 11_500}
    r = evaluate_exit(p, price=11_000, avg=10_000, hold=100, ma=ma)
    assert [s["rule"] for s in r["sells"]] == ["S1", "S2", "S3"]
    assert sum(s["qty"] for s in r["sells"]) == 100


def test_pre_arm_ma20_break_does_not_block_buy():
    p = _plan(fills=[{"step": 1, "price": 70_000, "qty": 100}], sell_flags={}, armed=False)
    bars = _bars([80_000] * 79 + [66_000])
    r = judge_plan(p, price=66_000, bars=bars, weekly_bars=None, hold=100, avg=70_000, today=date(2025, 6, 2))
    assert r["sells"] == []
    assert r["buy"] is not None

    p2 = _plan(fills=[{"step": 1, "price": 60_000, "qty": 100}])
    bars2 = _bars([80_000] * 79 + [57_000])
    r2 = judge_plan(p2, price=57_000, bars=bars2, weekly_bars=None, hold=100, avg=50_000, today=date(2025, 6, 2))
    assert r2["sells"] == []
    assert r2["buy"] is not None


# ── 연동 ──

def _store_with_plan(tmp_path, monkeypatch, *, enabled=True):
    import utils.rsi_ladder as mod

    s = LadderStore(tmp_path / "st.json")
    s.data["enabled"] = enabled
    monkeypatch.setattr(mod, "_STORE", s)
    return s


def test_allows_new_buy_window_and_liquidation_exempt(tmp_path, monkeypatch):
    from datetime import datetime
    from types import SimpleNamespace

    from utils.auto_trade_engine import allows_strategy_new_buy
    from utils.datetime_kst import KST

    _store_with_plan(tmp_path, monkeypatch)
    s = SimpleNamespace(liquidate_before_close=True, liquidate_time="15:00")
    day = datetime(2026, 10, 26, tzinfo=KST)  # 월요일
    assert allows_strategy_new_buy(s, "rsi_ladder", now=day.replace(hour=15, minute=5))[0]
    assert not allows_strategy_new_buy(s, "rsi_ladder", now=day.replace(hour=15, minute=25))[0]
    assert not allows_strategy_new_buy(s, "rsi_ladder", now=day.replace(hour=8, minute=59))[0]


def test_allows_new_buy_blocked_when_disabled(tmp_path, monkeypatch):
    from datetime import datetime
    from types import SimpleNamespace

    from utils.auto_trade_engine import allows_strategy_new_buy
    from utils.datetime_kst import KST

    _store_with_plan(tmp_path, monkeypatch, enabled=False)
    s = SimpleNamespace(liquidate_before_close=False)
    ok, reason = allows_strategy_new_buy(s, "rsi_ladder", now=datetime(2026, 10, 26, 10, 0, tzinfo=KST))
    assert not ok and "OFF" in reason


def test_ladder_pre_sell_qty_only_for_matching_sell(tmp_path, monkeypatch):
    from datetime import datetime
    from types import SimpleNamespace

    from managers.stop_loss_manager import StopLossManager

    s = _store_with_plan(tmp_path, monkeypatch)
    plan = s.create_plan(code="005930", name="삼성전자", budget=1_000_000, profile={})
    plan["status"] = "ACTIVE"
    plan["pending_sell"] = {"status": "SENT", "sent_utc": "2026-10-26T06:05:00", "pre_hold": 100, "qty": 50}
    pos = SimpleNamespace(strategy_key="rsi_ladder", stock_code="005930")
    new_sell = SimpleNamespace(created_at=datetime(2026, 10, 26, 6, 5, 2))
    old_sell = SimpleNamespace(created_at=datetime(2026, 10, 25, 6, 5, 0))
    assert StopLossManager._ladder_pre_sell_qty(pos, new_sell) == 100
    assert StopLossManager._ladder_pre_sell_qty(pos, old_sell) == 0
    other = SimpleNamespace(strategy_key="legacy", stock_code="005930")
    assert StopLossManager._ladder_pre_sell_qty(other, new_sell) == 0


def test_risk_gate_and_overnight_treat_ladder_as_swing():
    from utils.market_risk_gate import normalize_strategy_key, strategy_limited_when_bad
    from utils.overnight_keep import OvernightCandidate, select_overnight_keep

    assert normalize_strategy_key("rsi_ladder") == "rsi_ladder"
    assert strategy_limited_when_bad(None, "rsi_ladder") is False
    keep, _, liq = select_overnight_keep(
        [OvernightCandidate(position_id=1, strategy_key="rsi_ladder", pnl_rate=-12.0)], keep_slots=0,
    )
    assert keep == {1} and not liq


def test_ladder_exit_levels_show_no_stop():
    from types import SimpleNamespace

    from managers.stop_loss_manager import StopLossManager

    settings = SimpleNamespace(stop_loss_rate=5.0, take_profit_rate=10.0)
    assert StopLossManager.strategy_stop_loss_rate(settings, "rsi_ladder") is None
    assert StopLossManager.strategy_stop_loss_rate(settings, "legacy") == 5.0

    ex = {"effective_stop_price": 95_000, "stop_loss_price_pct": 95_000, "trailing_start_price": 110_000,
          "levels": [{"reason": "STOP_LOSS", "price": 95_000, "method": "PCT"}], "current_price": 98_000}
    out = StopLossManager.overlay_global_exit_settings(ex, 100_000, settings, "rsi_ladder")
    assert out["levels"] == []
    assert out["effective_stop_price"] is None and out["stop_loss_price_pct"] is None
    assert out["trailing_start_price"] is None
    assert out["stop_policy"].startswith("손절 없음")
    assert out["current_price"] == 98_000

    legacy = StopLossManager.overlay_global_exit_settings({"levels": []}, 100_000, settings, "legacy")
    assert legacy["effective_stop_price"] == 95_000
    assert "stop_policy" not in legacy


# ── 저장소 ──

def test_update_plan_only_while_waiting(tmp_path, monkeypatch):
    import pytest

    from managers.rsi_ladder_scheduler import LadderError, RsiLadderScheduler

    store = _store_with_plan(tmp_path, monkeypatch)
    plan = store.create_plan(code="005930", name="삼성전자", budget=1_000_000, profile={"step_pct": 5})
    sch = RsiLadderScheduler()
    updated = sch.update_plan(
        plan["id"], name="삼성전자우", budget=2_000_000, memo="조정",
        profile={"step_pct": 4, "max_steps": 8},
    )
    assert updated["name"] == "삼성전자우"
    assert updated["budget"] == 2_000_000
    assert updated["memo"] == "조정"
    assert updated["profile"]["step_pct"] == 4.0
    assert updated["profile"]["max_steps"] == 8
    assert updated["profile"]["weekly_lookback_weeks"] == 26

    plan["pending_buy"] = {"status": "QUEUED"}
    with pytest.raises(LadderError, match="매수가 시작"):
        sch.update_plan(plan["id"], budget=3_000_000)
    assert plan["budget"] == 2_000_000

    plan["pending_buy"] = None
    plan["status"] = "ACTIVE"
    plan["fills"] = [{"step": 1, "price": 70_000, "qty": 10}]
    with pytest.raises(LadderError, match="매수가 시작"):
        sch.update_plan(plan["id"], budget=3_000_000)
    assert plan["budget"] == 2_000_000


def test_bars_cache_stays_fresh_until_close_needs_today(monkeypatch):
    import time
    from datetime import datetime

    from managers.rsi_ladder_scheduler import RsiLadderScheduler

    monkeypatch.setattr("utils.market_hours.is_krx_trading_day", lambda now=None: True)
    bars = [{"date": date(2026, 10, 29), "close": 1.0}]
    assert RsiLadderScheduler._bars_are_fresh(time.time(), [], datetime(2026, 10, 30, 14, 0)) is False
    assert RsiLadderScheduler._bars_are_fresh(time.time(), bars, datetime(2026, 10, 30, 14, 0)) is True
    assert RsiLadderScheduler._bars_are_fresh(time.time(), bars, datetime(2026, 10, 30, 15, 45)) is False
    assert RsiLadderScheduler._bars_are_fresh(time.time() - 13 * 3600, bars, datetime(2026, 10, 30, 14, 0)) is False


def test_off_session_screen_uses_last_close_without_quote():
    import asyncio
    import time
    from datetime import datetime

    from managers.rsi_ladder_scheduler import RsiLadderScheduler

    sched = RsiLadderScheduler()
    sched._bar_disk_loaded = True
    bars = []
    d = date(2026, 10, 19)
    for i in range(10):
        while d.weekday() >= 5:
            d += timedelta(days=1)
        bars.append({"date": d, "open": 1000.0, "high": 1000.0, "low": 1000.0, "close": float(1000 + i), "volume": 1.0})
        d += timedelta(days=1)
    sched._bar_cache["005930"] = (time.time(), bars)

    async def _no_price(*_a, **_k):
        raise AssertionError("시세 API")

    sched._price = _no_price
    price, out, _weekly, live = asyncio.run(
        sched._market_inputs("005930", datetime(2026, 10, 31, 23, 0), allow_fetch=False)
    )
    assert live is False
    assert price == int(bars[-1]["close"])
    assert out[-1]["date"] == bars[-1]["date"]
    assert out[-1]["date"].weekday() < 5


def test_screen_state_does_not_wait_on_kiwoom():
    import asyncio
    import time

    from managers.rsi_ladder_scheduler import RsiLadderScheduler

    sched = RsiLadderScheduler()
    sched._bar_disk_loaded = True
    warmed = []
    sched._schedule_warm = lambda codes: warmed.extend(codes)
    sched._schedule_quotes = lambda codes, now: None
    sched.my_plans = lambda open_only=False: [{
        "id": "t1", "code": "005930", "name": "삼성전자", "budget": 1_000_000,
        "profile": {}, "status": "RSI_WAIT", "fills": [], "sells": [],
        "sell_flags": {}, "armed": False, "base_qty": 0, "peak_pnl_pct": 0.0,
        "pending_buy": None, "pending_sell": None,
    }]
    sched._holdings = lambda: ({}, {})

    async def _run():
        t0 = time.perf_counter()
        data = await sched.state()
        return data, time.perf_counter() - t0

    data, elapsed = asyncio.run(_run())
    assert elapsed < 10
    assert data["warming"] is True
    assert warmed == ["005930"]
    assert data["plans"][0]["market"]["pending"] is True
    assert "불러오는 중" in data["plans"][0]["market"]["error"]


def test_screen_state_reuses_reconciled_holdings(monkeypatch):
    import asyncio

    from managers.rsi_ladder_scheduler import RsiLadderScheduler

    sched = RsiLadderScheduler()
    sched._bar_disk_loaded = True
    plan = _plan()
    sched.my_plans = lambda open_only=False: [plan]
    sched._holdings = lambda: (_ for _ in ()).throw(AssertionError("중복 보유 조회"))
    sched._bar_entry = lambda _code, _now: ([{"date": date.today(), "close": 1000}], True)
    sched._schedule_quotes = lambda _codes, _now: None
    seen = {}

    async def _plan_view(p, mine, **_kwargs):
        seen["holdings"] = mine
        return p

    sched.plan_view = _plan_view
    monkeypatch.setattr("managers.rsi_ladder_scheduler._load_settings", lambda: None)
    monkeypatch.setattr("managers.rsi_ladder_scheduler._account_mode", lambda: "mock")
    holdings = {"005930": {"qty": 2, "avg": 1000}}

    data = asyncio.run(sched.state(holdings=holdings))

    assert data["plans"] == [plan]
    assert seen["holdings"] is holdings


def test_ladder_store_audits_plan_changes(tmp_path):
    import json

    from utils.rsi_ladder import LadderStore

    store = LadderStore(tmp_path / "ladder.json")
    plan = store.create_plan(code="005930", name="삼성전자", budget=1_000_000, profile={})

    entries = [json.loads(line) for line in store.audit_path.read_text(encoding="utf-8").splitlines()]
    commits = [entry for entry in entries if entry["action"] == "SAVE_COMMIT"]

    assert commits
    assert commits[-1]["pid"] > 0
    assert commits[-1]["caller"]["function"] == "test_ladder_store_audits_plan_changes"
    assert commits[-1]["new_plans"] == [{
        "id": plan["id"], "code": "005930", "name": "삼성전자", "status": "RSI_WAIT", "fills": 0,
    }]


def test_ladder_store_does_not_overwrite_unexpected_state(tmp_path):
    import json
    from pathlib import Path
    import pytest

    from utils.rsi_ladder import LadderStateConflictError, LadderStore

    path = tmp_path / "ladder.json"
    store = LadderStore(path)
    plan = store.create_plan(code="005930", name="삼성전자", budget=1_000_000, profile={})
    external_state = json.dumps({"enabled": False, "plans": {}, "events": []})
    path.write_text(external_state, encoding="utf-8")

    with pytest.raises(LadderStateConflictError):
        store.delete_plan(plan["id"])

    assert path.read_text(encoding="utf-8") == external_state
    entries = [json.loads(line) for line in store.audit_path.read_text(encoding="utf-8").splitlines()]
    conflict = next(entry for entry in entries if entry["action"] == "SAVE_CONFLICT")
    assert conflict["attempted_plans"] == []
    assert conflict["disk_plans"] == []
    assert Path(conflict["backup_path"]).exists()


def test_ladder_store_detects_and_attributes_another_writer(tmp_path):
    import json

    from utils.rsi_ladder import LadderStore

    path = tmp_path / "ladder.json"
    server_store = LadderStore(path)
    batch_store = LadderStore(path)
    batch_store.create_plan(code="005930", name="삼성전자", budget=1_000_000, profile={})

    assert server_store.verify_disk_state() is True
    entries = [json.loads(line) for line in server_store.audit_path.read_text(encoding="utf-8").splitlines()]
    changes = [entry for entry in entries if entry["action"] == "EXTERNAL_CHANGE"]
    assert len(changes) == 1
    assert changes[0]["attribution"] == "audited_writer"
    assert changes[0]["matching_commit"]["caller"]["function"] == "test_ladder_store_detects_and_attributes_another_writer"
    assert server_store.verify_disk_state() is True
    refreshed = [json.loads(line) for line in server_store.audit_path.read_text(encoding="utf-8").splitlines()]
    assert len([entry for entry in refreshed if entry["action"] == "EXTERNAL_CHANGE"]) == 1


def test_ladder_store_logs_unattributed_external_change(tmp_path):
    import json
    from pathlib import Path

    from utils.rsi_ladder import LadderStore

    path = tmp_path / "ladder.json"
    store = LadderStore(path)
    path.write_text('{"enabled":false,"plans":{},"events":[]}', encoding="utf-8")

    assert store.verify_disk_state() is True
    entries = [json.loads(line) for line in store.audit_path.read_text(encoding="utf-8").splitlines()]
    change = next(entry for entry in entries if entry["action"] == "EXTERNAL_CHANGE")
    assert change["attribution"] == "unattributed_external_writer"
    assert Path(change["backup_path"]).exists()


def test_ladder_store_preserves_corrupt_state_instead_of_starting_empty(tmp_path):
    import pytest

    from utils.rsi_ladder import LadderStore

    path = tmp_path / "ladder.json"
    path.write_text("{broken", encoding="utf-8")

    with pytest.raises(RuntimeError, match="손상"):
        LadderStore(path)

    assert list(tmp_path.glob("ladder_corrupt_*.json"))
    assert '"action": "LOAD_ERROR"' in (tmp_path / "ladder_audit.jsonl").read_text(encoding="utf-8")


def test_store_roundtrip(tmp_path):
    s = LadderStore(tmp_path / "st.json")
    plan = s.create_plan(code="005930", name="삼성전자", budget=1_000_000, profile={"step_pct": 4})
    s.set_enabled(True)
    s2 = LadderStore(tmp_path / "st.json")
    assert s2.enabled
    assert s2.get(plan["id"])["profile"]["step_pct"] == 4.0
    assert s2.open_plan_for("005930")["id"] == plan["id"]
    assert len(s2.data["events"]) == 2
