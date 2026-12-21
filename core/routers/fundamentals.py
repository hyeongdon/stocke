import logging
import asyncio
import re
import time
from fastapi import APIRouter, Depends, HTTPException
from typing import Any, Dict, List, Optional, Tuple
from core.models import ChartDrawing, get_auto_trade_settings_row, get_db
from sqlalchemy.orm import Session
from pydantic import BaseModel, Field
from utils.datetime_kst import kst_today
from core.app_context import kiwoom_api

logger = logging.getLogger(__name__)
router = APIRouter()


class ChartTrendLineRequest(BaseModel):
    i1: float
    p1: float
    i2: float
    p2: float


class ChartDrawingsRequest(BaseModel):
    price_lines: List[float] = Field(default_factory=list)
    trend_lines: List[ChartTrendLineRequest] = Field(default_factory=list)


@router.get("/fundamentals")
async def get_fundamentals(
    market: Optional[str] = None,
    as_of: Optional[str] = None,
    limit: int = 500,
    offset: int = 0,
    sort_by: str = "market_cap",
    sort_desc: bool = True,
    max_per: Optional[float] = None,
    max_pbr: Optional[float] = None,
    min_roe: Optional[float] = None,
    min_market_cap: Optional[float] = None,
    weekly_rsi_only: bool = False,
    daily_rsi_only: bool = False,
    weekly_williams_only: bool = False,
    daily_williams_only: bool = False,
    bowl_only: bool = False,
    ma2060_only: bool = False,
    ma2060_soon_only: bool = False,
    exclude_below_ma60: bool = False,
    stock_codes: Optional[str] = None,
    vp_near: Optional[str] = None,
    vp_target: str = "resist",
    vp_max_gap: float = 3.0,
    vp_min_share: float = 5.0,
    vp_downtrend: bool = True,
):
    """기본적분석 최신 스냅샷 목록. stock_codes로 지정한 종목 및 기술적·키움 조건식 필터를 지원한다.

    vp_near=1D:120 처럼 지정하면 위 매물대 하단까지 vp_max_gap% 이내 종목만 남긴다.
    vp_target=poc 이면 대신 현재가 아래 POC 까지 vp_max_gap% 이내 종목만 남긴다.
    """
    try:
        from utils.fundamental_mart_store import list_latest
        from utils.technical_mart_store import get_latest_map_by_codes
        from utils.condition_code_sets import (
            BOWL, DAILY_RSI, DAILY_WILLIAMS, MA2060, MA2060_SOON, TREND_BREAK, WEEKLY_RSI,
            WEEKLY_WILLIAMS,
        )
        from datetime import datetime as dt

        as_of_date = None
        if as_of:
            as_of_date = dt.strptime(as_of.strip()[:10], "%Y-%m-%d").date()
        cond_sets = {}
        for cs, active in (
            (TREND_BREAK, exclude_below_ma60),
            (WEEKLY_RSI, weekly_rsi_only),
            (DAILY_RSI, daily_rsi_only),
            (WEEKLY_WILLIAMS, weekly_williams_only),
            (DAILY_WILLIAMS, daily_williams_only),
            (BOWL, bowl_only),
            (MA2060, ma2060_only),
            (MA2060_SOON, ma2060_soon_only),
        ):
            cond_sets[cs.key] = await cs.get_codes() if active else cs.cached_codes()
        requested_stock_codes = None
        if stock_codes is not None:
            requested_stock_codes = []
            for raw_code in stock_codes.split(","):
                code = raw_code.strip().upper()
                if code.startswith("A"):
                    code = code[1:]
                if not code.isdigit() or not 1 <= len(code) <= 6:
                    raise HTTPException(status_code=400, detail="stock_codes는 쉼표로 구분한 1~6자리 종목코드여야 합니다")
                requested_stock_codes.append(code.zfill(6))
            requested_stock_codes = sorted(set(requested_stock_codes))
        condition_stock_codes = None
        for key, active in (
            ("weekly_rsi", weekly_rsi_only),
            ("daily_rsi", daily_rsi_only),
            ("weekly_williams", weekly_williams_only),
            ("daily_williams", daily_williams_only),
            ("bowl", bowl_only),
            ("ma2060", ma2060_only),
            ("ma2060_soon", ma2060_soon_only),
        ):
            if active:
                codes = cond_sets[key]["codes"]
                condition_stock_codes = (
                    codes if condition_stock_codes is None else condition_stock_codes & codes
                )
        vp_interval, vp_lookback = "1D", 120
        if vp_near:
            from utils.volume_profile_store import find_poc_approach, find_resistance_near

            try:
                tf, lb = vp_near.upper().split(":")
                vp_interval, vp_lookback = tf, int(lb)
            except ValueError:
                raise HTTPException(status_code=400, detail="vp_near 형식은 1D:120 / 1W:52")
            if vp_target == "poc":
                vp_rows = find_poc_approach(
                    vp_interval,
                    vp_lookback,
                    max_gap_pct=vp_max_gap,
                    downtrend_only=vp_downtrend,
                    limit=10000,
                )
            else:
                vp_rows = find_resistance_near(
                    vp_interval,
                    vp_lookback,
                    max_gap_pct=vp_max_gap,
                    min_share=vp_min_share,
                    downtrend_only=vp_downtrend,
                    limit=10000,
                )
            vp_codes = {r["stock_code"] for r in vp_rows}
            condition_stock_codes = (
                vp_codes if condition_stock_codes is None else condition_stock_codes & vp_codes
            )
        if condition_stock_codes is not None:
            condition_stock_codes = sorted(condition_stock_codes)
        if requested_stock_codes is not None:
            favorite_code_set = set(requested_stock_codes)
            condition_stock_codes = (
                requested_stock_codes
                if condition_stock_codes is None
                else sorted(favorite_code_set.intersection(condition_stock_codes))
            )
        trend_break = cond_sets["trend_break"]
        break_codes = trend_break["codes"]
        exclude_codes = sorted(break_codes) if exclude_below_ma60 else None
        result = list_latest(
            market=market,
            as_of_date=as_of_date,
            limit=min(limit, 2000),
            offset=max(offset, 0),
            sort_by=sort_by,
            sort_desc=sort_desc,
            max_per=max_per,
            max_pbr=max_pbr,
            min_roe=min_roe,
            min_market_cap=min_market_cap,
            stock_codes=condition_stock_codes,
            exclude_codes=exclude_codes,
        )
        items = result.get("items") or []
        tech = get_latest_map_by_codes([it["stock_code"] for it in items])
        from utils.volume_profile_store import get_map_by_codes as get_vp_map

        vp_map = get_vp_map([it["stock_code"] for it in items], vp_interval, vp_lookback)
        for it in items:
            vp = vp_map.get(it["stock_code"]) or {}
            it["vp_resist_low"] = vp.get("resist_low")
            it["vp_resist_gap_pct"] = vp.get("resist_gap_pct")
            it["vp_resist_share"] = vp.get("resist_share")
            it["vp_poc_price"] = vp.get("poc_price")
            it["vp_poc_gap_pct"] = vp.get("poc_gap_pct")
            it["vp_downtrend"] = vp.get("downtrend")
            t = tech.get(it["stock_code"]) or {}
            it["weekly_rsi14"] = t.get("weekly_rsi14")
            it["weekly_rsi14_min26"] = t.get("weekly_rsi14_min26")
            it["daily_rsi14"] = t.get("rsi14")
            it["below_ma60"] = it["stock_code"] in break_codes if trend_break["fetched_at"] else None
            for key in ("weekly_rsi", "daily_rsi", "weekly_williams", "daily_williams", "bowl", "ma2060", "ma2060_soon"):
                cs = cond_sets[key]
                it[f"{key}_hit"] = it["stock_code"] in cs["codes"] if cs["fetched_at"] else None
        result["condition_sets"] = [
            {k: cs[k] for k in ("key", "label", "condition_name", "count", "fetched_at", "error")}
            for cs in cond_sets.values()
        ]
        return result
    except HTTPException:
        raise
    except ValueError:
        raise HTTPException(status_code=400, detail="as_of 형식은 YYYY-MM-DD")
    except Exception as e:
        logger.error(f"기본적분석 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="기본적분석 조회 실패")


@router.get("/fundamentals/summary")
async def get_fundamentals_summary(as_of: Optional[str] = None):
    """기본적분석 마트 현황 (총 건수·시장별 분포)."""
    try:
        from utils.fundamental_mart_store import get_summary
        from datetime import datetime as dt

        as_of_date = None
        if as_of:
            as_of_date = dt.strptime(as_of.strip()[:10], "%Y-%m-%d").date()
        return get_summary(as_of_date=as_of_date)
    except ValueError:
        raise HTTPException(status_code=400, detail="as_of 형식은 YYYY-MM-DD")
    except Exception as e:
        logger.error(f"기본적분석 현황 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="기본적분석 현황 조회 실패")


@router.get("/fundamentals/{stock_code}")
async def get_fundamental_by_code(stock_code: str):
    """종목코드별 최신 기본적분석 스냅샷."""
    try:
        from utils.fundamental_mart_store import get_latest_by_code

        row = get_latest_by_code(stock_code)
        if not row:
            raise HTTPException(status_code=404, detail="해당 종목의 기본적분석 데이터가 없습니다")
        return row
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"기본적분석 조회 오류 ({stock_code}): {e}")
        raise HTTPException(status_code=500, detail="기본적분석 조회 실패")


@router.get("/fundamentals/{stock_code}/profile")
async def get_fundamental_company_profile(stock_code: str):
    """종목 회사 개요·동종업종 (네이버 온디맨드)."""
    import asyncio

    try:
        from utils.naver_company_profile import fetch_company_profile

        row = await asyncio.to_thread(fetch_company_profile, stock_code)
        if not row.get("ok"):
            raise HTTPException(
                status_code=404,
                detail=row.get("error") or "회사 개요를 찾지 못했습니다",
            )
        return row
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"회사 개요 조회 오류 ({stock_code}): {e}")
        raise HTTPException(status_code=500, detail="회사 개요 조회 실패")


@router.get("/fundamentals/{stock_code}/research-reports")
async def get_fundamental_research_reports(stock_code: str):
    """네이버 종목 리서치 보고서 링크 (최근 1년, 온디맨드)."""
    try:
        from utils.naver_research_reports import (
            NaverResearchError,
            fetch_research_reports,
        )

        return await asyncio.to_thread(fetch_research_reports, stock_code)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except NaverResearchError as e:
        logger.warning(f"네이버 리서치 조회 실패 ({stock_code}): {e}")
        raise HTTPException(status_code=502, detail="네이버 리서치 자료 조회 실패")
    except Exception as e:
        logger.error(f"네이버 리서치 조회 오류 ({stock_code}): {e}")
        raise HTTPException(status_code=500, detail="네이버 리서치 조회 실패")


@router.get("/fundamentals/{stock_code}/drawings")
def get_chart_drawings(stock_code: str, db: Session = Depends(get_db)):
    code = stock_code.strip().upper()
    if code.startswith("A"):
        code = code[1:]
    if not re.fullmatch(r"\d{6}", code):
        raise HTTPException(status_code=400, detail="종목코드 형식이 올바르지 않습니다")

    try:
        rows = db.query(ChartDrawing).filter(ChartDrawing.stock_code == code).all()
        return {
            "drawings": {
                row.interval: {"price_lines": row.price_lines, "trend_lines": row.trend_lines}
                for row in rows
            }
        }
    except Exception as e:
        logger.error(f"차트 선 조회 오류 ({code}): {e}")
        raise HTTPException(status_code=500, detail="차트 선 조회에 실패했습니다")


@router.put("/fundamentals/{stock_code}/drawings/{interval}")
def save_chart_drawings(
    stock_code: str,
    interval: str,
    request: ChartDrawingsRequest,
    db: Session = Depends(get_db),
):
    code = stock_code.strip().upper()
    if code.startswith("A"):
        code = code[1:]
    if not re.fullmatch(r"\d{6}", code):
        raise HTTPException(status_code=400, detail="종목코드 형식이 올바르지 않습니다")
    if interval not in {"1D", "1W", "1MO"}:
        raise HTTPException(status_code=400, detail="차트 주기가 올바르지 않습니다")
    if len(request.price_lines) > 500 or len(request.trend_lines) > 500:
        raise HTTPException(status_code=400, detail="차트 선은 주기별 최대 500개까지 저장할 수 있습니다")

    try:
        row = (
            db.query(ChartDrawing)
            .filter(ChartDrawing.stock_code == code, ChartDrawing.interval == interval)
            .one_or_none()
        )
        if row is None:
            row = ChartDrawing(stock_code=code, interval=interval)
            db.add(row)
        row.price_lines = request.price_lines
        row.trend_lines = [line.dict() for line in request.trend_lines]
        db.commit()
        return {"saved": True}
    except Exception as e:
        db.rollback()
        logger.error(f"차트 선 저장 오류 ({code}, {interval}): {e}")
        raise HTTPException(status_code=500, detail="차트 선 저장에 실패했습니다")


def _recent_trading_days(count: int) -> List[str]:
    """최근 N개 KRX 거래일 (YYYY-MM-DD, 오늘 포함·주말 제외)."""
    from datetime import timedelta

    days: List[str] = []
    cur = kst_today()
    while len(days) < max(int(count or 1), 1):
        if cur.weekday() < 5:
            days.append(cur.strftime("%Y-%m-%d"))
        cur -= timedelta(days=1)
    days.reverse()
    return days


def _normalize_chart_interval(interval: str) -> str:
    raw = (interval or "5M").strip().upper()
    if raw in {"1MO", "MO", "MONTH", "MONTHLY"}:
        return "1MO"
    if raw in {"1W", "W", "WEEK", "WEEKLY"}:
        return "1W"
    if raw in {"1D", "D", "DAY", "DAILY"}:
        return "1D"
    if raw in {"15M", "M15", "15MIN"}:
        return "15M"
    return "5M"


def _parse_chart_rows(chart_data: Optional[List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    """키움 일·주·월봉 dict → 정수 OHLCV 행 (종가 0 제외)."""
    rows: List[Dict[str, Any]] = []
    for item in chart_data or []:
        try:
            row = {
                "timestamp": item.get("timestamp"),
                "open": int(float(item.get("open") or 0)),
                "high": int(float(item.get("high") or 0)),
                "low": int(float(item.get("low") or 0)),
                "close": int(float(item.get("close") or 0)),
                "volume": int(float(item.get("volume") or 0)),
            }
        except (TypeError, ValueError):
            continue
        if row["close"] > 0:
            rows.append(row)
    return rows


def _rwm_chart_settings() -> Dict[str, Any]:
    """RWM 밥그릇 파라미터 (사용자 설정 반영) — 분석 차트 지표 기준."""
    from utils.rwm_bowl import params_from_settings

    settings = None
    try:
        for db in get_db():
            settings = get_auto_trade_settings_row(db)
            break
    except Exception as e:
        logger.debug(f"RWM 설정 조회 실패 — 기본값 사용: {e}")
    return params_from_settings(settings)


def _indicator_chart_payload(
    stock_code: str,
    interval: str,
    rows: List[Dict[str, Any]],
    display_bars: int,
    unit: str,
    **extra: Any,
) -> Dict[str, Any]:
    """MA·RSI·%R 계산 → 표시 구간 자르기 → 신호·최신값·설정값 응답."""
    from utils.chart_indicators import (
        annotate_indicators,
        chart_params,
        detect_signals,
        ma_periods_for_interval,
        warmup_warning,
    )

    ma_periods = ma_periods_for_interval(interval)
    cp = chart_params(interval, _rwm_chart_settings())
    annotate_indicators(rows, cp, ma_periods=ma_periods)
    start = max(0, len(rows) - display_bars)
    # 표시 구간 앞쪽의 워밍업 봉(MA(최장)·%R·RSI 중 하나라도 비는 봉)은 잘라서 완성된 첫 봉부터 표시한다.
    # 완성 봉이 하나도 없으면(DB 이력이 워밍업보다 짧음) 자르지 않고 기존 경고를 유지한다.
    ma_max = max(ma_periods)
    first_full = next(
        (
            i for i in range(start, len(rows))
            if rows[i].get(f"ma{ma_max}") is not None
            and rows[i].get("wr") is not None
            and rows[i].get("rsi") is not None
        ),
        None,
    )
    warmup_trimmed = 0
    if first_full is not None and first_full > start:
        warmup_trimmed = first_full - start
        start = first_full
    shown = rows[start:]
    last = shown[-1] if shown else {}
    history_exhausted = False
    try:
        from utils.chart_ohlcv_mart_store import FULL_SOURCE, get_meta

        meta = get_meta(stock_code, interval) or {}
        history_exhausted = str(meta.get("source") or "") == FULL_SOURCE
    except Exception:
        history_exhausted = bool(extra.get("history_exhausted"))
    return {
        "stock_code": stock_code,
        "interval": interval,
        "bars": shown,
        "display_bars": len(shown),
        "warmup_trimmed_bars": warmup_trimmed,
        "ma_latest": {f"ma{n}": last.get(f"ma{n}") for n in ma_periods},
        "signals": detect_signals(rows, cp, start=start),
        "indicator_latest": {"rsi": last.get("rsi"), "wr": last.get("wr")},
        "params": cp,
        "warning": warmup_warning(
            shown,
            unit,
            ma_periods=ma_periods,
            available_bars=len(rows),
            history_exhausted=history_exhausted,
        ),
        "history_exhausted": history_exhausted,
        **extra,
    }


def _with_warmup(interval: str, display_bars: int) -> int:
    """표시 봉 + 최장 MA 계산에 필요한 앞쪽 봉."""
    from utils.chart_indicators import ma_periods_for_interval

    return int(display_bars) + max(ma_periods_for_interval(interval)) - 1


def _clamp_display_bars(bars: Any, default: int, lo: int, hi: int) -> int:
    try:
        return min(max(int(bars or default), lo), hi)
    except (TypeError, ValueError):
        return default


# 마트가 표시 구간은 채우지만 MA 워밍업(min_bars)에는 모자랄 때, 응답은 마트로 즉시 내보내고
# 키움 보강은 백그라운드에서 (종목×간격당) 쿨다운마다 한 번만 · 전역 직렬로 수행한다.
_MART_UPGRADE_COOLDOWN_SEC = 6 * 3600
_mart_upgrade_last: Dict[Tuple[str, str], float] = {}
_mart_upgrade_inflight: set = set()
_mart_upgrade_tasks: set = set()
_mart_upgrade_lock = asyncio.Lock()


async def _upgrade_mart_series(stock_code: str, interval: str, fetch_cap: int, mart_len: int) -> None:
    """마트가 짧은 시리즈를 키움으로 한 번 보강해 write-through (요청 경로 밖)."""
    from utils.chart_ohlcv_mart_store import upsert_series

    try:
        async with _mart_upgrade_lock:
            raw = await kiwoom_api.get_stock_chart_data(
                stock_code, interval, max_bars=fetch_cap, allow_off_hours=True,
            )
            rows = _parse_chart_rows(raw)
            if rows and len(rows) > mart_len:
                upsert_series(stock_code, interval, rows, source="kiwoom", merge=True)
                logger.info(
                    f"📈 [CHART_MART] 백그라운드 보강 {stock_code}/{interval}: {mart_len}→{len(rows)}봉"
                )
    except Exception as e:
        logger.debug(f"차트 OHLCV 마트 백그라운드 보강 실패 ({stock_code}/{interval}): {e}")
    finally:
        _mart_upgrade_inflight.discard((stock_code, interval))


def _schedule_mart_upgrade(stock_code: str, interval: str, fetch_cap: int, mart_len: int) -> bool:
    """쿨다운·중복 확인 후 백그라운드 보강 예약. 예약했으면 True."""
    key = (stock_code, interval)
    now_ts = time.time()
    if key in _mart_upgrade_inflight:
        return False
    if now_ts - _mart_upgrade_last.get(key, 0.0) < _MART_UPGRADE_COOLDOWN_SEC:
        return False
    _mart_upgrade_last[key] = now_ts
    _mart_upgrade_inflight.add(key)
    task = asyncio.create_task(_upgrade_mart_series(stock_code, interval, fetch_cap, mart_len))
    _mart_upgrade_tasks.add(task)  # 참조 유지 (GC 방지)
    task.add_done_callback(_mart_upgrade_tasks.discard)
    return True


async def _load_ohlcv_rows(
    stock_code: str,
    interval: str,
    *,
    prefer_mart: bool = True,
    persist: bool = True,
    min_bars: Optional[int] = None,
    accept_bars: Optional[int] = None,
) -> Tuple[List[Dict[str, Any]], str]:
    """분석 차트용 OHLCV — 마트 우선, 없으면 키움 API 폴백(+선택적 write-through).

    min_bars: 이상적인 봉 수(표시 봉 + MA 워밍업). 마트가 이보다 짧으면 키움으로 보강한다.
    accept_bars: 최소 허용 봉 수(보통 표시 봉 수). 마트가 min_bars 에는 모자라도 이만큼은 채우면
        요청을 막지 않고 마트로 즉시 응답하고, 보강은 백그라운드(`_schedule_mart_upgrade`)로 돌린다.
        (앞쪽 MA 는 일시적으로 비지만 보강 후 다음 조회부터 마트에서 완전한 워밍업으로 나간다.)
    반환: (rows, source)  source = mart | kiwoom | mixed
    """
    from utils.chart_ohlcv_mart_store import get_bars, upsert_series

    fetch_cap = max(int(min_bars or 0), 0) or None
    mart_rows: List[Dict[str, Any]] = []
    if prefer_mart:
        mart_rows = _parse_chart_rows(get_bars(stock_code, interval))
        if mart_rows:
            if fetch_cap is None or len(mart_rows) >= fetch_cap:
                return mart_rows, "mart"
            if accept_bars and len(mart_rows) >= int(accept_bars):
                _schedule_mart_upgrade(stock_code, interval, fetch_cap, len(mart_rows))
                return mart_rows, "mart"

    raw = await kiwoom_api.get_stock_chart_data(
        stock_code, interval, max_bars=fetch_cap, allow_off_hours=True,
    )
    rows = _parse_chart_rows(raw)
    if rows and persist:
        try:
            upsert_series(stock_code, interval, rows, source="kiwoom", merge=True)
        except Exception as e:
            logger.debug(f"차트 OHLCV 마트 저장 실패 ({stock_code}/{interval}): {e}")
    if rows and len(rows) >= len(mart_rows):
        return rows, "kiwoom"
    if mart_rows:
        return mart_rows, "mart"
    return rows, "kiwoom"


# 장중 일봉 라이브 보강(ka10081) — 종목당 짧은 TTL로 재조회·주봉(일봉 병합) 중복 호출 줄임
_LIVE_DAILY_CACHE_TTL_SEC = 45.0
# 장중 자동매매가 슬롯을 점유하면 수 초 대기 — 차트 응답을 막지 않도록 짧게만 기다리고 오늘 봉은 생략
_LIVE_DAILY_SLOT_WAIT_SEC = 1.5
_live_daily_cache: Dict[str, Tuple[float, List[Dict[str, Any]]]] = {}


async def _append_live_daily_bars(
    stock_code: str, rows: List[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], bool]:
    """마트 일봉 뒤에 키움 ka10081 최신 봉(마트 이후 일자 · 장중 오늘 봉)을 붙인다. 마트에는 저장하지 않는다."""
    from utils.chart_indicators import row_date
    from utils.market_hours import daily_bar_settled_date

    last_d = row_date(rows[-1]) if rows else None
    settled = daily_bar_settled_date()
    if last_d is not None and settled is not None and last_d >= settled:
        return rows, False

    code = str(stock_code or "").strip().zfill(6)
    now_ts = time.time()
    cached = _live_daily_cache.get(code)
    if cached and (now_ts - cached[0]) < _LIVE_DAILY_CACHE_TTL_SEC:
        live = cached[1]
    else:
        try:
            raw = await kiwoom_api.get_stock_chart_data(
                stock_code, "1D", allow_off_hours=True,
                max_slot_wait=_LIVE_DAILY_SLOT_WAIT_SEC,
            )
        except Exception as e:
            logger.debug(f"오늘 일봉 조회 실패 ({stock_code}): {e}")
            return rows, False
        live = _parse_chart_rows(raw)
        if live:
            _live_daily_cache[code] = (now_ts, live)

    newer = [r for r in live if last_d is None or ((d := row_date(r)) is not None and d > last_d)]
    if not newer:
        return rows, False
    newer.sort(key=lambda r: str(r.get("timestamp") or ""))
    return rows + newer, True


@router.get("/fundamentals/{stock_code}/chart")
async def get_fundamental_chart(
    stock_code: str,
    interval: str = "1D",
    bars: Optional[int] = None,
    refresh: bool = False,
):
    """분석 화면용 차트 — bars 파라미터로 표시 구간 지정 (기본적분석 기본값 · 분석차트는 더 길게 요청).

    기본은 chart_ohlcv_mart 우선 조회. refresh=true 이면 키움 API를 다시 치고 마트에 갱신한다.
    월봉은 키움 ka10083, 주봉은 ka10082, 일봉은 ka10081 응답을 사용한다.
    """
    try:
        norm_interval = _normalize_chart_interval(interval)

        if norm_interval in ("1D", "1W", "1MO"):
            from utils.chart_indicators import (
                mark_daily_partial,
                mark_monthly_partial,
                merge_weekly_rows,
                resample_weekly_ohlcv,
            )
            from utils.datetime_kst import now_kst

            now = now_kst().replace(tzinfo=None)
            prefer_mart = not bool(refresh)

            if norm_interval == "1MO":
                # 기본적분석 기본 24개월 · 분석>차트는 최대 10년(120)
                display = _clamp_display_bars(bars, 24, 24, 140)
                monthly_rows, src = await _load_ohlcv_rows(
                    stock_code, "1MO", prefer_mart=prefer_mart,
                    min_bars=_with_warmup("1MO", display), accept_bars=display,
                )
                if not monthly_rows:
                    raise HTTPException(
                        status_code=404,
                        detail="월봉 데이터를 찾지 못했습니다 (마트·키움 API 빈 응답)",
                    )
                mark_monthly_partial(monthly_rows, now)
                return _indicator_chart_payload(
                    stock_code, "1MO", monthly_rows, display, "월",
                    source_monthly_bars=len(monthly_rows),
                    data_source=src,
                )

            # 기본적분석 기본 189일 · 분석>차트는 최대 2년(504)
            daily_display = _clamp_display_bars(bars, 189, 30, 620) if norm_interval == "1D" else None
            daily_rows, daily_src = await _load_ohlcv_rows(
                stock_code, "1D", prefer_mart=prefer_mart,
                min_bars=_with_warmup("1D", daily_display) if daily_display else None,
                accept_bars=daily_display,
            )
            if daily_src == "mart" and daily_rows:
                daily_rows, appended = await _append_live_daily_bars(stock_code, daily_rows)
                if appended:
                    daily_src = "mixed"

            if norm_interval == "1D":
                if not daily_rows:
                    raise HTTPException(
                        status_code=404,
                        detail="일봉 데이터를 찾지 못했습니다 (마트·키움 API 빈 응답)",
                    )
                mark_daily_partial(daily_rows, now)
                return _indicator_chart_payload(
                    stock_code, "1D", daily_rows, daily_display or 189, "일",
                    source_daily_bars=len(daily_rows),
                    data_source=daily_src,
                )

            # 기본적분석 기본 104주 · 분석>차트는 최대 5년(260)
            display = _clamp_display_bars(bars, 104, 26, 300)
            api_weeks, week_src = await _load_ohlcv_rows(
                stock_code, "1W", prefer_mart=prefer_mart,
                min_bars=_with_warmup("1W", display), accept_bars=display,
            )
            # 일봉 마트만 있어도 주봉 리샘플로 표시 가능
            weekly_rows = merge_weekly_rows(
                api_weeks, resample_weekly_ohlcv(daily_rows, now=now), now=now,
            )
            if not weekly_rows:
                raise HTTPException(
                    status_code=404,
                    detail="주봉 데이터를 찾지 못했습니다 (마트·키움 API 빈 응답)",
                )
            data_source = (
                "mart" if daily_src == "mart" and (week_src == "mart" or not api_weeks)
                else ("kiwoom" if daily_src == "kiwoom" and week_src == "kiwoom" else "mixed")
            )
            return _indicator_chart_payload(
                stock_code, "1W", weekly_rows, display, "주",
                source_daily_bars=len(daily_rows),
                source_weekly_bars=len(api_weeks),
                data_source=data_source,
            )

        # 분석 화면 체감속도를 위해 기본은 최근 1거래일만 조회하고,
        # 데이터가 없을 때만 직전 거래일로 1회 폴백한다.
        tic_scope = "15" if norm_interval == "15M" else "5"
        fetch_dates = _recent_trading_days(2)

        all_bars: List[Dict[str, Any]] = []
        warnings: List[str] = []
        last_error = ""
        used_dates: List[str] = []
        for fd in reversed(fetch_dates):
            result = await kiwoom_api.get_intraday_chart_for_date(
                stock_code, fd, tic_scope=tic_scope, max_pages=1,
            )
            if result.get("warning"):
                warnings.append(str(result["warning"]))
            if result.get("error") and not result.get("bars"):
                last_error = str(result["error"])
            bars = result.get("bars") or []
            if bars:
                all_bars = bars
                used_dates = [fd]
                break

        seen: set = set()
        minute_rows: List[Dict[str, Any]] = []
        for b in sorted(all_bars, key=lambda x: x.get("timestamp", "")):
            ts = b.get("timestamp")
            if not ts or ts in seen:
                continue
            seen.add(ts)
            try:
                minute_rows.append({
                    "timestamp": ts,
                    "open": int(float(b.get("open") or 0)),
                    "high": int(float(b.get("high") or 0)),
                    "low": int(float(b.get("low") or 0)),
                    "close": int(float(b.get("close") or 0)),
                    "volume": int(float(b.get("volume") or 0)),
                })
            except (TypeError, ValueError):
                continue

        if not minute_rows:
            raise HTTPException(
                status_code=404,
                detail=last_error or "분봉 데이터를 찾을 수 없습니다",
            )

        date_range = [used_dates[0], used_dates[0]] if used_dates else []
        return {
            "stock_code": stock_code,
            "interval": norm_interval,
            "date_range": date_range,
            "bars": minute_rows,
            "warning": " · ".join(dict.fromkeys(warnings)) if warnings else None,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"분석 차트 조회 오류 ({stock_code}): {e}")
        raise HTTPException(status_code=500, detail="분석 차트 조회 실패")
