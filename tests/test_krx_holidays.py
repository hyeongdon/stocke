"""KRX 휴장일 시드와 거래일 판정."""
from datetime import date, datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from managers.market_open_scheduler import MarketOpenScheduler
from utils.krx_holiday_store import SEED_2027, SEED_HOLIDAYS
from utils.market_hours import is_krx_trading_day, trading_day_block_reason

KST = ZoneInfo("Asia/Seoul")


def test_generated_2026_weekdays_match_known_calendar():
    from utils.krx_holiday_calendar import krx_weekday_holidays

    got = {day.isoformat(): name for day, name in krx_weekday_holidays(2026)}
    assert got == {
        "2026-01-01": "신정",
        "2026-02-16": "설날",
        "2026-02-17": "설날",
        "2026-02-18": "설날",
        "2026-03-02": "삼일절(대체)",
        "2026-05-01": "근로자의날",
        "2026-05-05": "어린이날",
        "2026-05-25": "부처님오신날(대체)",
        "2026-07-17": "제헌절",
        "2026-08-17": "광복절(대체)",
        "2026-09-24": "추석",
        "2026-09-25": "추석",
        "2026-10-05": "개천절(대체)",
        "2026-10-09": "한글날",
        "2026-12-25": "성탄절",
        "2026-12-31": "연말휴장",
    }
    assert "2026-06-03" not in got


def test_generated_2027_matches_seed():
    from utils.krx_holiday_calendar import krx_weekday_holidays

    got = [(day.isoformat(), name) for day, name in krx_weekday_holidays(2027)]
    assert got == list(SEED_2027)


def test_year_end_rolls_back_when_dec_31_is_weekend():
    from utils.krx_holiday_calendar import krx_weekday_holidays

    got = {day.isoformat(): name for day, name in krx_weekday_holidays(2028)}
    assert "2028-01-01" not in got
    assert got["2028-12-29"] == "연말휴장"


def test_sync_year_inserts_only_missing(tmp_path, monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from core.models import KrxHoliday
    from utils.krx_holiday_store import sync_year_holidays

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    KrxHoliday.__table__.create(bind=engine)
    session = sessionmaker(bind=engine)()
    session.add(
        KrxHoliday(
            holiday_date=date(2028, 1, 26),
            name="설날",
            is_closed=True,
            source="manual",
        )
    )
    session.commit()
    monkeypatch.setattr("core.models.get_db", lambda: iter([session]))

    added = sync_year_holidays(2028)
    rows = {row.holiday_date.isoformat(): row.source for row in session.query(KrxHoliday).all()}
    assert added == len(rows) - 1
    assert rows["2028-01-26"] == "manual"
    assert rows["2028-12-29"] == "batch"
    session.close()
    engine.dispose()


def test_seed_includes_2027_new_year():
    dates = {ds for ds, _name in SEED_HOLIDAYS}
    assert "2026-12-31" in dates
    assert "2027-01-01" in dates
    assert ("2027-01-01", "신정") in SEED_2027
    assert len(SEED_2027) == 16


def test_new_year_2027_is_not_trading_day(monkeypatch):
    holidays = {date(2027, 1, 1)}
    monkeypatch.setattr("utils.market_hours.is_krx_holiday", lambda day: day in holidays)
    now = datetime(2027, 1, 1, 14, 40, tzinfo=KST)
    assert is_krx_trading_day(now) is False
    reason = trading_day_block_reason(now)
    assert reason is not None
    assert "휴장" in reason


@pytest.mark.asyncio
async def test_market_open_stops_engines_on_holiday(monkeypatch):
    stopped = {"n": 0}

    async def _fake_apply(enabled):
        stopped["enabled"] = enabled
        stopped["n"] += 1

    monkeypatch.setattr(
        "managers.market_open_scheduler.is_weekday",
        lambda now=None: False,
    )
    monkeypatch.setattr(
        "managers.market_open_scheduler.engines_running",
        lambda: True,
    )
    monkeypatch.setattr(
        "managers.market_open_scheduler.as_kst",
        lambda now=None: datetime(2027, 1, 1, 14, 40, tzinfo=KST),
    )
    monkeypatch.setattr(
        "managers.market_open_scheduler.trading_day_block_reason",
        lambda now=None: "거래소 휴장일(2027-01-01 신정)",
    )
    monkeypatch.setattr(
        "managers.market_open_scheduler.get_db",
        lambda: iter([object()]),
    )
    monkeypatch.setattr(
        "managers.market_open_scheduler.get_auto_trade_settings_row",
        lambda _db: SimpleNamespace(is_enabled=True),
    )
    monkeypatch.setattr(
        "core.app_context.apply_auto_trade_state",
        _fake_apply,
    )
    monkeypatch.setattr(
        "managers.market_open_scheduler.log_activity",
        lambda *a, **k: None,
    )

    scheduler = MarketOpenScheduler()
    await scheduler._tick()
    assert stopped["n"] == 1
    assert stopped["enabled"] is False


def test_ladder_state_marks_holiday(tmp_path, monkeypatch):
    import asyncio

    import utils.rsi_ladder as ladder_mod
    from managers.rsi_ladder_scheduler import RsiLadderScheduler
    from utils.rsi_ladder import LadderStore

    store = LadderStore(tmp_path / "holiday.json")
    monkeypatch.setattr(ladder_mod, "_STORE", store)
    monkeypatch.setattr(
        "utils.market_hours.is_krx_trading_day",
        lambda now=None: False,
    )
    monkeypatch.setattr(
        "utils.market_hours.trading_day_block_reason",
        lambda now=None: "거래소 휴장일(2027-01-01 신정)",
    )
    sched = RsiLadderScheduler()
    monkeypatch.setattr(sched, "my_plans", lambda *a, **k: [])
    monkeypatch.setattr(sched, "_holdings", lambda: ({}, {}))
    monkeypatch.setattr(sched, "_bar_entry", lambda *a, **k: ([], True))

    payload = asyncio.run(sched.state())
    assert payload["is_trading_day"] is False
    assert "신정" in (payload["trading_day_block_reason"] or "")
