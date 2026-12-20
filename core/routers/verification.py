import logging
from fastapi import APIRouter, HTTPException
from typing import Any, Dict, List, Optional
from datetime import datetime
from core.models import get_db
from sqlalchemy.orm import Session
from core.app_context import kiwoom_api

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("/api/stock-exit-replay")
async def api_stock_exit_replay(
    code: str,
    entry_date: str,
    strategy: str = "legacy",
    entry_price_mode: str = "close",
    days: int = 5,
    force_exit: bool = True,
    resolution: str = "15m",
):
    """전략 프로필 기준 진입·청산 시뮬레이션.

    resolution=15m(기본): 15분봉 · 최대 7거래일
    resolution=5m: 5분봉(단일 종목 정밀) · 최대 7거래일
    resolution=1d: 일봉 장기(최대 365일)
    """
    import re
    from utils.stock_exit_replay import STRATEGY_ALIASES, run_stock_exit_replay_async

    if not re.match(r"^\d{4}-\d{2}-\d{2}$", (entry_date or "").strip()[:10]):
        raise HTTPException(status_code=400, detail="entry_date는 YYYY-MM-DD 형식이어야 합니다.")
    mode = (entry_price_mode or "close").strip().lower()
    if mode not in ("close", "next_open"):
        raise HTTPException(status_code=400, detail="entry_price_mode는 close 또는 next_open")
    strat = (strategy or "legacy").strip().lower()
    if strat not in STRATEGY_ALIASES:
        raise HTTPException(
            status_code=400,
            detail="strategy는 legacy | sangtta | breakout | ymgp | jongga | fractal 중 하나여야 합니다.",
        )
    res = (resolution or "15m").strip().lower()
    if res not in ("15m", "15", "5m", "5", "intraday", "minute", "1d", "daily", "day"):
        raise HTTPException(status_code=400, detail="resolution은 5m · 15m 또는 1d")

    is_5m = res in ("5m", "5")
    is_intraday = is_5m or res in ("15m", "15", "intraday", "minute")
    day_limit = min(max(int(days), 1), 7) if is_intraday else min(max(int(days), 10), 365)
    resolved = "5m" if is_5m else ("15m" if is_intraday else "1d")

    try:
        result = await run_stock_exit_replay_async(
            code,
            entry_date.strip()[:10],
            strategy=strat,
            entry_price_mode=mode,
            days=day_limit,
            force_exit=bool(force_exit),
            resolution=resolved,
        )
        if not result.get("success"):
            raise HTTPException(status_code=404, detail=result.get("error") or "시뮬레이션 실패")
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"청산 시뮬레이션 오류: {e}")
        raise HTTPException(status_code=500, detail="청산 시뮬레이션 중 오류가 발생했습니다.")


@router.get("/api/strategy-day-verify/conditions")
async def api_strategy_day_verify_conditions(strategy: str = "sangtta"):
    """검증 전용 조건식 목록 (설정 기준, 주문 없음)."""
    from utils.stock_exit_replay import STRATEGY_ALIASES
    from utils.strategy_day_verify import list_verify_conditions

    strat = (strategy or "sangtta").strip().lower()
    if strat not in STRATEGY_ALIASES:
        raise HTTPException(
            status_code=400,
            detail="strategy는 legacy | sangtta | breakout | ymgp | jongga | fractal 중 하나여야 합니다.",
        )
    result = list_verify_conditions(strat)
    if not result.get("success"):
        raise HTTPException(status_code=400, detail=result.get("error") or "목록 조회 실패")
    return result


@router.get("/api/strategy-day-verify")
async def api_strategy_day_verify(
    strategy: str = "sangtta",
    trade_date: Optional[str] = None,
    condition_names: Optional[str] = None,
    limit: int = 8,
    run_sim: bool = True,
    hold_days: int = 1,
    pause_sec: float = 3.2,
    stream: bool = False,
):
    """검증 전용 조건식 1개 편입 종목 당일 검증 (게이트 + 15분봉 시뮬, 주문 없음).

    stream=true 이면 NDJSON (event: start|progress|stock|done|error) 로 진행률 전송.
    pause_sec: 종목 사이 대기(초), API 최소간격(기본 3s)보다 여유 있게.
    """
    import json
    import re
    from fastapi.responses import StreamingResponse
    from utils.datetime_kst import kst_today
    from utils.stock_exit_replay import STRATEGY_ALIASES
    from utils.strategy_day_verify import iter_strategy_day_verify, run_strategy_day_verify

    strat = (strategy or "sangtta").strip().lower()
    if strat not in STRATEGY_ALIASES:
        raise HTTPException(
            status_code=400,
            detail="strategy는 legacy | sangtta | breakout | ymgp | jongga | fractal 중 하나여야 합니다.",
        )
    day = (trade_date or "").strip()[:10] or kst_today().isoformat()
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", day):
        raise HTTPException(status_code=400, detail="trade_date는 YYYY-MM-DD 형식이어야 합니다.")

    lim = min(max(int(limit), 1), 20)
    hold = min(max(int(hold_days), 1), 7)
    pause = max(0.0, min(float(pause_sec), 5.0))

    if stream:
        async def _gen():
            try:
                async for ev in iter_strategy_day_verify(
                    strat,
                    day,
                    condition_names=condition_names,
                    limit=lim,
                    run_sim=bool(run_sim),
                    hold_days=hold,
                    pause_sec=pause,
                ):
                    yield json.dumps(ev, ensure_ascii=False) + "\n"
            except Exception as e:
                logger.error(f"당일 전략 검증 스트림 오류: {e}")
                yield json.dumps(
                    {"event": "error", "success": False, "error": "당일 전략 검증 중 오류가 발생했습니다."},
                    ensure_ascii=False,
                ) + "\n"

        return StreamingResponse(
            _gen(),
            media_type="application/x-ndjson",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    try:
        result = await run_strategy_day_verify(
            strat,
            day,
            condition_names=condition_names,
            limit=lim,
            run_sim=bool(run_sim),
            hold_days=hold,
            pause_sec=pause,
        )
        if not result.get("success"):
            raise HTTPException(status_code=400, detail=result.get("error") or "당일 검증 실패")
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"당일 전략 검증 오류: {e}")
        raise HTTPException(status_code=500, detail="당일 전략 검증 중 오류가 발생했습니다.")


@router.get("/verification/trades")
async def get_verification_trades(limit: int = 100, date: Optional[str] = None):
    """자동매매 라운드트립 검증 — 매수/매도 시각·조건·계산식.
    date: YYYY-MM-DD (KST 기준). 매수 또는 매도가 해당 일자인 건만 표시.
    date=this_week — 이번 주 월~금(KST). 생략 또는 all 이면 전체.
    """
    try:
        from utils.trade_verification import build_verification_report

        for db in get_db():
            session: Session = db
            return await build_verification_report(
                session,
                limit=min(max(limit, 1), 500),
                trade_date=date,
            )
        return {"success": False, "error": "DB 연결 실패"}
    except Exception as e:
        logger.error(f"검증 리포트 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="검증 리포트 조회 중 오류가 발생했습니다.")

@router.get("/verification/chart")
async def get_verification_intraday_chart(
    stock_code: str,
    date: str,
    end_date: Optional[str] = None,
    interval: str = "5M",
    buy_time: Optional[str] = None,
    sell_time: Optional[str] = None,
    sell_date: Optional[str] = None,
    buy_price: Optional[int] = None,
    sell_price: Optional[int] = None,
):
    """매매 구간 분봉 차트 — 매수·매도일 봉을 한 차트로 합침."""
    import re
    from datetime import timedelta

    if not re.match(r"^\d{4}-\d{2}-\d{2}$", (date or "").strip()[:10]):
        raise HTTPException(status_code=400, detail="date는 YYYY-MM-DD 형식이어야 합니다.")
    interval_key = (interval or "5M").strip().upper()
    if interval_key not in {"5M", "5", "15M", "15"}:
        raise HTTPException(status_code=400, detail="interval은 5M 또는 15M")
    tic_scope = "5" if interval_key in {"5M", "5"} else "15"
    resolved_interval = f"{tic_scope}M"

    start_s = date.strip()[:10]
    end_s = (end_date or sell_date or start_s).strip()[:10]
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", end_s):
        end_s = start_s

    try:
        d0 = datetime.strptime(start_s, "%Y-%m-%d").date()
        d1 = datetime.strptime(end_s, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(status_code=400, detail="날짜 형식이 올바르지 않습니다.")

    if d1 < d0:
        d0, d1 = d1, d0

    fetch_dates: List[str] = []
    cur = d0
    while cur <= d1 and len(fetch_dates) < 7:
        fetch_dates.append(cur.strftime("%Y-%m-%d"))
        cur += timedelta(days=1)

    # EMA(90) 예열용 선행 3거래일. 차트에는 기존 매매 구간만 표시한다.
    warmup_dates: List[str] = []
    cur = d0 - timedelta(days=1)
    while len(warmup_dates) < 3:
        if cur.weekday() < 5:
            warmup_dates.append(cur.strftime("%Y-%m-%d"))
        cur -= timedelta(days=1)
    warmup_dates.reverse()

    all_bars: List[Dict[str, Any]] = []
    ema_seed_bars: List[Dict[str, Any]] = []
    warnings: List[str] = []
    cached_any = False
    last_error = ""

    for fd in warmup_dates + fetch_dates:
        result = await kiwoom_api.get_intraday_chart_for_date(
            stock_code, fd, tic_scope=tic_scope, max_pages=3 if tic_scope == "5" else 1
        )
        if result.get("cached"):
            cached_any = True
        if result.get("warning"):
            warnings.append(str(result["warning"]))
        if result.get("error") and not result.get("bars"):
            last_error = str(result["error"])
        fetched_bars = result.get("bars") or []
        if fd in warmup_dates:
            ema_seed_bars.extend(fetched_bars)
        else:
            all_bars.extend(fetched_bars)

    seen: set = set()
    bars: List[Dict[str, Any]] = []
    for b in sorted(all_bars, key=lambda x: x.get("timestamp", "")):
        ts = b.get("timestamp")
        if ts and ts not in seen:
            seen.add(ts)
            bars.append(b)

    markers: Dict[str, Any] = {}
    if buy_time:
        markers["buy"] = {"time": buy_time, "price": buy_price}
    if sell_time:
        markers["sell"] = {"time": sell_time, "price": sell_price}

    date_range = [fetch_dates[0], fetch_dates[-1]] if fetch_dates else [start_s]
    ok = bool(bars)

    return {
        "success": ok,
        "stock_code": stock_code,
        "date": start_s,
        "date_range": date_range,
        "interval": resolved_interval,
        "bars": bars,
        "ema_seed_closes": [
            b.get("close") for b in sorted(ema_seed_bars, key=lambda x: x.get("timestamp", ""))
            if b.get("close") is not None
        ],
        "bar_count": len(bars),
        "markers": markers,
        "error": None if ok else (last_error or "분봉 데이터가 없습니다"),
        "warning": " · ".join(dict.fromkeys(warnings)) if warnings else None,
        "cached": cached_any,
    }
