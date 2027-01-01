"""해당 연도의 KRX 평일 휴장일.

주말은 호출 쪽에서 이미 휴장으로 본다. 여기서는 평일에만 쉬는 날을 만든다.
기준은 관공서 공휴일(2026-05-11 시행, 제헌절·노동절 포함)과
거래소 연말 휴장(12월 31일, 그날이 쉬는 날이면 직전 거래일)이다.
임시공휴일과 선거일은 해마다 달라서 넣지 않는다.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Dict, List, Tuple

from korean_lunar_calendar import KoreanLunarCalendar

# 제헌절이 다시 공휴일이 된 해. 그 이전에는 거래소도 제헌절에 열었다.
CONSTITUTION_HOLIDAY_FROM = 2026

Holiday = Tuple[date, str]


@dataclass(frozen=True)
class _Rule:
    day: date
    name: str
    # sat_sun: 토·일이면 대체 / sunday: 일요일이면 대체 / none: 대체 없음
    weekend: str
    overlap: bool


def _lunar_solar(year: int, month: int, day: int) -> date:
    calendar = KoreanLunarCalendar()
    if not calendar.setLunarDate(year, month, day, False):
        raise ValueError(f"음력 {year}-{month:02d}-{day:02d} 을 양력으로 바꾸지 못했습니다")
    return date(calendar.solarYear, calendar.solarMonth, calendar.solarDay)


def _add(rules: List[_Rule], day: date, name: str, weekend: str, overlap: bool) -> None:
    rules.append(_Rule(day, name, weekend, overlap))


def _base_rules(year: int) -> List[_Rule]:
    rules: List[_Rule] = []
    _add(rules, date(year, 1, 1), "신정", "none", False)
    _add(rules, date(year, 3, 1), "삼일절", "sat_sun", True)
    if year >= CONSTITUTION_HOLIDAY_FROM:
        _add(rules, date(year, 7, 17), "제헌절", "sat_sun", True)
    _add(rules, date(year, 8, 15), "광복절", "sat_sun", True)
    _add(rules, date(year, 10, 3), "개천절", "sat_sun", True)
    _add(rules, date(year, 10, 9), "한글날", "sat_sun", True)
    _add(rules, date(year, 5, 1), "근로자의날", "sat_sun", True)
    _add(rules, date(year, 5, 5), "어린이날", "sat_sun", True)
    _add(rules, date(year, 6, 6), "현충일", "none", False)
    _add(rules, date(year, 12, 25), "성탄절", "sat_sun", True)

    seollal = _lunar_solar(year, 1, 1)
    for offset in (-1, 0, 1):
        _add(rules, seollal + timedelta(days=offset), "설날", "sunday", True)
    _add(rules, _lunar_solar(year, 4, 8), "부처님오신날", "sat_sun", True)
    chuseok = _lunar_solar(year, 8, 15)
    for offset in (-1, 0, 1):
        _add(rules, chuseok + timedelta(days=offset), "추석", "sunday", True)
    return rules


def _needs_substitute(day: date, group: List[_Rule]) -> bool:
    weekend = day.weekday() >= 5
    sunday = day.weekday() == 6
    if weekend and any(rule.weekend == "sat_sun" for rule in group):
        return True
    if sunday and any(rule.weekend == "sunday" for rule in group):
        return True
    if not weekend and len(group) > 1 and any(rule.overlap for rule in group):
        return True
    return False


def _next_open(day: date, closed: set) -> date:
    cursor = day + timedelta(days=1)
    while cursor.weekday() >= 5 or cursor in closed:
        cursor += timedelta(days=1)
    return cursor


def _substitute_name(group: List[_Rule]) -> str:
    names = []
    for rule in group:
        if rule.name not in names:
            names.append(rule.name)
    return "·".join(names) + "(대체)"


def krx_weekday_holidays(year: int) -> List[Holiday]:
    """그해 평일 휴장일. 주말과 임시공휴일·선거일은 제외한다."""
    rules = _base_rules(year)
    grouped: Dict[date, List[_Rule]] = {}
    for rule in rules:
        grouped.setdefault(rule.day, []).append(rule)

    closed = set(grouped)
    named: Dict[date, str] = {}
    for day, group in grouped.items():
        names = []
        for rule in group:
            if rule.name not in names:
                names.append(rule.name)
        named[day] = "·".join(names)

    for day in sorted(day for day, group in grouped.items() if _needs_substitute(day, group)):
        extra = _next_open(day, closed)
        closed.add(extra)
        named.setdefault(extra, _substitute_name(grouped[day]))

    year_end = date(year, 12, 31)
    if year_end.weekday() >= 5 or year_end in closed:
        cursor = year_end - timedelta(days=1)
        while cursor.weekday() >= 5 or cursor in closed:
            cursor -= timedelta(days=1)
        named.setdefault(cursor, "연말휴장")
    else:
        named[year_end] = "연말휴장"

    out = [
        (day, name)
        for day, name in named.items()
        if day.year == year and day.weekday() < 5
    ]
    out.sort(key=lambda item: item[0])
    return out
