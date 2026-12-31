"""뉴스 키워드 거래일 신선도."""
from datetime import date

from utils import keyword_freshness as freshness


def test_cutoff_includes_today_and_two_prior_trading_days(monkeypatch):
    monkeypatch.setattr(freshness, "is_krx_holiday", lambda day: False)
    # 2026-12-31 목요일. 직전 거래일은 12-30, 12-29.
    assert freshness.keyword_cutoff_date(date(2026, 12, 31)) == date(2026, 12, 29)


def test_stale_after_two_trading_days(monkeypatch):
    monkeypatch.setattr(freshness, "is_krx_holiday", lambda day: False)
    as_of = date(2026, 12, 31)
    assert freshness.keyword_stats_are_stale(date(2026, 12, 31), as_of=as_of) is False
    assert freshness.keyword_stats_are_stale(date(2026, 12, 30), as_of=as_of) is False
    assert freshness.keyword_stats_are_stale(date(2026, 12, 29), as_of=as_of) is True
    assert freshness.keyword_stats_are_stale(date(2026, 8, 24), as_of=as_of) is True


def test_weekend_does_not_count_as_trading_day(monkeypatch):
    monkeypatch.setattr(freshness, "is_krx_holiday", lambda day: False)
    # 금~월: 토·일은 건너뛰고 월만 거래일 1일? 
    # older=금 다음날부터 newer=월까지: 토,일,월 → 거래일 1
    assert freshness.trading_days_between(date(2026, 12, 25), date(2026, 12, 28)) == 1
