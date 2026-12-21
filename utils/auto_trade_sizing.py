"""자동매매 매수 금액·수량·전략별 슬롯 기본값·주문 경로 계산 (설정 → 숫자, DB/API 무관)."""
from __future__ import annotations

from datetime import datetime
from typing import Optional, Tuple
from core.models import AutoTradeSettings
from utils.market_hours import is_krx_session

DEFAULT_SANGTTA_BUY_AMOUNT = 500_000  # 상따 1회 매수 기본 소액
DEFAULT_SANGTTA_MAX_SLOTS = 2
DEFAULT_LEGACY_MAX_SLOTS = 4
DEFAULT_BREAKOUT_BUY_AMOUNT = 1_000_000
DEFAULT_BREAKOUT_MAX_SLOTS = 1
DEFAULT_JONGGA_BUY_AMOUNT = 1_000_000
DEFAULT_JONGGA_MAX_SLOTS = 1
DEFAULT_FRACTAL_MAX_SLOTS = 1
DEFAULT_FRACTAL_WATCH_SLOTS = 5


def is_deposit_pct_buy_unit(settings: Optional[AutoTradeSettings]) -> bool:
    unit = str(getattr(settings, "buy_amount_unit", "WON") or "WON").upper()
    return unit in ("DEPOSIT_PCT", "PCT", "PERCENT", "PERCENTAGE")


def deposit_pct_to_won(deposit: int, pct: Optional[float]) -> int:
    try:
        d = max(0, int(deposit or 0))
        p = float(pct) if pct is not None else 0.0
    except (TypeError, ValueError):
        return 0
    if d <= 0 or p <= 0:
        return 0
    return int(d * min(p, 100.0) / 100.0)


def resolve_buy_amount_won(
    settings: Optional[AutoTradeSettings],
    *,
    amount_won: Optional[int],
    deposit_pct: Optional[float],
    deposit: Optional[int],
    default_won: int = 0,
) -> int:
    """buy_amount_unit에 따라 원 단위 매수금 산출."""
    if is_deposit_pct_buy_unit(settings):
        won = deposit_pct_to_won(int(deposit or 0), deposit_pct)
        if won > 0:
            return won
        # 비중 미입력 시 기존 원화 값으로 폴백
    try:
        amt = int(amount_won or 0)
    except (TypeError, ValueError):
        amt = 0
    return amt if amt > 0 else int(default_won or 0)


def effective_sangtta_buy_amount(
    settings: Optional[AutoTradeSettings],
    deposit: Optional[int] = None,
) -> int:
    """상따 1회 매수 금액. 미설정/0이면 기본 소액."""
    if not settings:
        return DEFAULT_SANGTTA_BUY_AMOUNT
    return resolve_buy_amount_won(
        settings,
        amount_won=getattr(settings, "sangtta_buy_amount", None),
        deposit_pct=getattr(settings, "sangtta_buy_deposit_pct", None),
        deposit=deposit,
        default_won=DEFAULT_SANGTTA_BUY_AMOUNT,
    )


def effective_sangtta_max_slots(settings: Optional[AutoTradeSettings]) -> int:
    if not settings:
        return DEFAULT_SANGTTA_MAX_SLOTS
    try:
        n = int(getattr(settings, "sangtta_max_slots", 0) or 0)
    except (TypeError, ValueError):
        n = 0
    return n if n > 0 else DEFAULT_SANGTTA_MAX_SLOTS


def effective_legacy_max_slots(settings: Optional[AutoTradeSettings]) -> int:
    try:
        slots = int(getattr(settings, "legacy_max_slots", 0) or 0)
    except (TypeError, ValueError):
        slots = 0
    return slots if slots > 0 else DEFAULT_LEGACY_MAX_SLOTS


def effective_breakout_buy_amount(
    settings: Optional[AutoTradeSettings],
    deposit: Optional[int] = None,
) -> int:
    if not settings:
        return DEFAULT_BREAKOUT_BUY_AMOUNT
    return resolve_buy_amount_won(
        settings,
        amount_won=getattr(settings, "breakout_buy_amount", None),
        deposit_pct=getattr(settings, "breakout_buy_deposit_pct", None),
        deposit=deposit,
        default_won=DEFAULT_BREAKOUT_BUY_AMOUNT,
    )


def effective_breakout_max_slots(settings: Optional[AutoTradeSettings]) -> int:
    try:
        slots = int(getattr(settings, "breakout_max_slots", 0) or 0)
    except (TypeError, ValueError):
        slots = 0
    return slots if slots > 0 else DEFAULT_BREAKOUT_MAX_SLOTS


def jongga_total_buy_amount(
    settings: Optional[AutoTradeSettings],
    deposit: Optional[int] = None,
) -> int:
    """종가배팅 1종목 전체 예산(분할 전)."""
    if not settings:
        return DEFAULT_JONGGA_BUY_AMOUNT
    return resolve_buy_amount_won(
        settings,
        amount_won=getattr(settings, "jongga_buy_amount", None),
        deposit_pct=getattr(settings, "jongga_buy_deposit_pct", None),
        deposit=deposit,
        default_won=DEFAULT_JONGGA_BUY_AMOUNT,
    )


def effective_jongga_buy_amount(
    settings: Optional[AutoTradeSettings],
    deposit: Optional[int] = None,
    *,
    entry_leg: int = 1,
) -> int:
    if not settings:
        return DEFAULT_JONGGA_BUY_AMOUNT
    total = jongga_total_buy_amount(settings, deposit=deposit)
    try:
        from utils.jongga_engine import leg_fraction

        frac = leg_fraction(settings, entry_leg)
    except Exception:
        frac = 1.0 if int(entry_leg or 1) <= 1 else 0.0
    amt = int(total * frac)
    # 분할 시 최소 1원 이상(수량 계산은 executor에서)
    if frac > 0 and amt <= 0 and total > 0:
        amt = max(1, total // 100)
    return amt


def effective_jongga_max_slots(settings: Optional[AutoTradeSettings]) -> int:
    try:
        slots = int(getattr(settings, "jongga_max_slots", 0) or 0)
    except (TypeError, ValueError):
        slots = 0
    return slots if slots > 0 else DEFAULT_JONGGA_MAX_SLOTS


def effective_fractal_max_slots(settings: Optional[AutoTradeSettings]) -> int:
    try:
        slots = int(getattr(settings, "fractal_max_slots", 0) or 0)
    except (TypeError, ValueError):
        slots = 0
    return slots if slots > 0 else DEFAULT_FRACTAL_MAX_SLOTS


def effective_fractal_watch_slots(settings: Optional[AutoTradeSettings]) -> int:
    try:
        slots = int(getattr(settings, "fractal_watch_slots", 0) or 0)
    except (TypeError, ValueError):
        slots = 0
    return slots if slots > 0 else DEFAULT_FRACTAL_WATCH_SLOTS


DEFAULT_MA1592_MAX_SLOTS = 2


def effective_ma1592_max_slots(settings: Optional[AutoTradeSettings]) -> int:
    try:
        slots = int(getattr(settings, "ma1592_max_slots", 0) or 0)
    except (TypeError, ValueError):
        slots = 0
    return slots if slots > 0 else DEFAULT_MA1592_MAX_SLOTS


DEFAULT_RWM_MAX_SLOTS = 5


def effective_rwm_max_slots(settings: Optional[AutoTradeSettings]) -> int:
    try:
        slots = int(getattr(settings, "rwm_max_slots", 0) or 0)
    except (TypeError, ValueError):
        slots = 0
    return slots if slots > 0 else DEFAULT_RWM_MAX_SLOTS


def effective_min_change_rate(settings: AutoTradeSettings) -> Optional[float]:
    if settings.min_change_rate_buy is not None:
        return float(settings.min_change_rate_buy)
    if settings.signal_min_threshold is not None:
        return float(settings.signal_min_threshold)
    return None


def buy_price_skip_reason(
    settings: AutoTradeSettings,
    price: int,
    change_rate: Optional[float],
) -> Optional[str]:
    if settings.buy_below_price and price > int(settings.buy_below_price):
        return f"매수가 상한 초과 ({price:,} > {int(settings.buy_below_price):,})"
    min_rate = effective_min_change_rate(settings)
    if min_rate is not None and float(change_rate or 0) < min_rate:
        cr = float(change_rate or 0)
        return f"등락률 미달 ({cr:.2f}% < {min_rate:g}%)"
    return None


def passes_buy_price_conditions(
    settings: AutoTradeSettings,
    price: int,
    change_rate: Optional[float],
) -> bool:
    return buy_price_skip_reason(settings, price, change_rate) is None


def cash_reserve_pct(settings: AutoTradeSettings) -> float:
    pct = getattr(settings, "cash_reserve_pct", None)
    if pct is None:
        return 10.0
    return max(0.0, min(100.0, float(pct)))


def compute_investable_cash(deposit: int, settings: Optional[AutoTradeSettings] = None) -> Tuple[int, int]:
    """예수금에서 현금 보유 비율을 남기고 매수 가능 금액을 반환. (investable, reserve)"""
    deposit = max(0, int(deposit or 0))
    if not settings:
        return deposit, 0
    pct = cash_reserve_pct(settings)
    if pct <= 0:
        return deposit, 0
    reserve = int(deposit * pct / 100)
    return max(0, deposit - reserve), reserve


def cap_buy_amount_by_cash(amount: int, investable_cash: int) -> int:
    if investable_cash <= 0 or amount <= 0:
        return 0
    return min(int(amount), investable_cash)


def normalize_pyramid_amounts(
    initial_min_amount: Optional[int],
    initial_max_amount: Optional[int],
) -> Tuple[int, int]:
    """역피라미딩 금액 정규화 — initial_max=약한 신호(큰 금액), initial_min=강한 신호(작은 금액)."""
    a = int(initial_min_amount or 0)
    b = int(initial_max_amount or 0)
    if a <= 0 and b <= 0:
        return 0, 0
    if a <= 0:
        return b, b
    if b <= 0:
        return a, a
    return min(a, b), max(a, b)


def compute_buy_amount(
    settings: AutoTradeSettings,
    change_rate: Optional[float] = None,
    is_add_buy: bool = False,
    deposit: Optional[int] = None,
) -> int:
    if is_add_buy:
        return resolve_buy_amount_won(
            settings,
            amount_won=settings.add_buy_amount or settings.initial_min_amount or settings.max_invest_amount,
            deposit_pct=getattr(settings, "add_buy_deposit_pct", None),
            deposit=deposit,
            default_won=0,
        )

    method = (settings.sizing_method or "FIXED").upper()
    imin = resolve_buy_amount_won(
        settings,
        amount_won=settings.initial_min_amount or settings.max_invest_amount,
        deposit_pct=getattr(settings, "initial_min_deposit_pct", None),
        deposit=deposit,
        default_won=0,
    )
    imax = resolve_buy_amount_won(
        settings,
        amount_won=settings.initial_max_amount or settings.max_invest_amount or imin,
        deposit_pct=getattr(settings, "initial_max_deposit_pct", None),
        deposit=deposit,
        default_won=imin,
    )

    if method == "PYRAMIDING" and change_rate is not None:
        strong_amt, weak_amt = normalize_pyramid_amounts(imin, imax)
        smin = float(settings.signal_min_threshold if settings.signal_min_threshold is not None else 2)
        smax = float(settings.signal_max_threshold if settings.signal_max_threshold is not None else 10)
        rate = float(change_rate)
        if smax <= smin or weak_amt <= 0:
            return weak_amt or strong_amt
        # 역피라미딩: 등락률이 높을수록 금액 감소 (변동성·손절 리스크 완화)
        if rate <= smin:
            amount = weak_amt
        elif rate >= smax:
            amount = strong_amt
        else:
            ratio = (rate - smin) / (smax - smin)
            amount = int(weak_amt - (weak_amt - strong_amt) * ratio)
        return max(strong_amt, min(weak_amt, amount))

    strong_amt, weak_amt = normalize_pyramid_amounts(imin, imax)
    if method == "PYRAMIDING":
        return weak_amt or strong_amt
    return max(imax, imin)


def compute_quantity(amount: int, price: int, max_shares: int = 1000) -> int:
    if not price or price <= 0 or amount <= 0:
        return 0
    qty = amount // price
    if qty < 1:
        return 0
    return min(qty, max_shares)


def order_params(settings: AutoTradeSettings, current_price: int) -> Tuple[int, str]:
    """(주문가격, trde_tp) — MARKET=0원/3, LIMIT=현재가/0."""
    method = (settings.order_method or "MARKET").upper()
    if method == "LIMIT" and current_price > 0:
        return current_price, "0"
    return 0, "3"


def buy_order_route(
    settings: Optional[AutoTradeSettings],
    current_price: int,
    now: Optional[datetime] = None,
    *,
    force_market: bool = False,
) -> Tuple[int, str, str]:
    """(주문가격, trde_tp, dmst_stex_tp).

    KRX 정규장(09:00~15:30): 설정 그대로(기본 시장가/KRX). force_market 이면 설정 무관 시장가.
    NXT 연장(그 외 거래 가능 시간): 시장가 미지원 → SOR+지정가.
    """
    price, trde = order_params(settings, current_price) if settings else (0, "3")
    if force_market:
        price, trde = 0, "3"
    if is_krx_session(now):
        return price, trde, "KRX"
    px = int(current_price or 0)
    if px <= 0:
        px = int(price or 0)
    return px, "0", "SOR"
