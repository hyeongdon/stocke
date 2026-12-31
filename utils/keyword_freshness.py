"""뉴스 키워드 신선도 — 거래일 기준."""
from __future__ import annotations

from datetime import date, timedelta
from typing import Optional

from utils.datetime_kst import kst_today
from utils.market_hours import is_krx_holiday

KEYWORD_STALE_TRADING_DAYS = 2
KEYWORD_LOOKBACK_TRADING_DAYS = 3


def is_trading_day(day: date) -> bool:
    if day.weekday() >= 5:
        return False
    return not is_krx_holiday(day)


def shift_trading_days(day: date, steps: int) -> date:
    """steps>0 이면 과거, steps<0 이면 미래 거래일."""
    if steps == 0:
        return day
    direction = -1 if steps > 0 else 1
    left = abs(int(steps))
    cur = day
    guard = 0
    while left > 0 and guard < 60:
        cur = cur + timedelta(days=direction)
        guard += 1
        if is_trading_day(cur):
            left -= 1
    return cur


def trading_days_between(older: date, newer: date) -> int:
    """older 다음날부터 newer까지 거래일 수. 같은 날이면 0."""
    if older >= newer:
        return 0
    n = 0
    cur = older
    guard = 0
    while cur < newer and guard < 60:
        cur = cur + timedelta(days=1)
        guard += 1
        if is_trading_day(cur):
            n += 1
    return n


def keyword_cutoff_date(
    as_of: Optional[date] = None,
    *,
    lookback_trading_days: int = KEYWORD_LOOKBACK_TRADING_DAYS,
) -> date:
    day = as_of or kst_today()
    # 당일 포함 lookback 거래일. 3이면 당일+직전 2거래일.
    steps = max(0, int(lookback_trading_days) - 1)
    return shift_trading_days(day, steps)


def keyword_stats_are_stale(
    biz_date: Optional[date],
    *,
    as_of: Optional[date] = None,
    stale_trading_days: int = KEYWORD_STALE_TRADING_DAYS,
) -> bool:
    if biz_date is None:
        return True
    today = as_of or kst_today()
    return trading_days_between(biz_date, today) >= int(stale_trading_days)
