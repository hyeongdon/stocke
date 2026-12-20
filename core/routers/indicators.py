import logging
import asyncio
import re
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from typing import List, Optional
from core.models import get_db
from sqlalchemy.orm import Session
from pydantic import BaseModel, Field
from core.app_context import kiwoom_api
from core.routers.fundamentals import get_fundamental_chart

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("/indicators/trade/latest")
async def indicators_trade_latest(grain: str = "tag", limit_tags: int = 50):
    """최신 월 수출입 + 시계열. grain=tag|mti|hs|hs6|hs10."""
    try:
        from utils.trade_industry_store import GRAINS, list_latest_by_grain

        g = (grain or "tag").strip().lower()
        if g not in GRAINS:
            raise HTTPException(status_code=400, detail="grain must be tag|mti|hs|hs6|hs10")

        def _fetch():
            for db in get_db():
                return list_latest_by_grain(db, grain=g, limit_keys=limit_tags)
            return None

        result = await asyncio.to_thread(_fetch)
        if result is None:
            raise HTTPException(status_code=500, detail="DB 연결 실패")
        return {"success": True, **result}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"indicators trade latest 오류: {e}")
        raise HTTPException(status_code=500, detail="수출입 지표 조회 실패")


@router.get("/indicators/trade/monthly")
async def indicators_trade_monthly(
    grain: str = "tag",
    grain_key: Optional[str] = None,
    period_from: Optional[str] = None,
    period_to: Optional[str] = None,
    limit: int = 500,
):
    """수출입 월간 시계열 (grain=tag|mti|hs|hs6|hs10)."""
    try:
        from utils.trade_industry_store import GRAINS, list_trade_monthly

        g = (grain or "tag").strip().lower()
        if g not in GRAINS:
            raise HTTPException(status_code=400, detail="grain must be tag|mti|hs|hs6|hs10")

        def _fetch():
            for db in get_db():
                return list_trade_monthly(
                    db,
                    grain=g,
                    grain_key=grain_key,
                    period_from=period_from,
                    period_to=period_to,
                    limit=limit,
                )
            return None

        items = await asyncio.to_thread(_fetch)
        if items is None:
            raise HTTPException(status_code=500, detail="DB 연결 실패")
        return {"success": True, "items": items}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"indicators trade monthly 오류: {e}")
        raise HTTPException(status_code=500, detail="수출입 월간 조회 실패")


class HsIndustryMapRequest(BaseModel):
    hs_code: str = Field(min_length=4, max_length=16)
    industry_code: Optional[str] = Field(default=None, max_length=10)
    note: Optional[str] = Field(default=None, max_length=200)


class HsIndustryMapBulkRequest(BaseModel):
    hs_codes: List[str] = Field(min_length=1, max_length=500)
    industry_code: str = Field(min_length=1, max_length=10)
    overwrite: bool = False


class TradeRepresentativeStockRequest(BaseModel):
    grain: str = Field(min_length=1, max_length=10)
    grain_key: str = Field(min_length=1, max_length=80)
    stock_code: str = Field(min_length=1, max_length=20)
    stock_name: str = Field(min_length=1, max_length=100)


@router.get("/indicators/trade/hs-industry-map")
def indicators_hs_industry_map(grain: str = "hs10", db: Session = Depends(get_db)):
    """HS→업종 수동 매핑 입력 화면용 목록 (grain=hs|hs6|hs10, 최근 12개월 수출액 순)."""
    from utils.hs_industry_map_store import list_entries

    try:
        return {"success": True, **list_entries(db, grain=grain)}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"hs-industry-map 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="HS 업종 매핑 조회 실패")


@router.put("/indicators/trade/hs-industry-map")
def indicators_hs_industry_map_save(body: HsIndustryMapRequest, db: Session = Depends(get_db)):
    """HS 코드 1건의 업종·비고 저장. 업종·비고가 모두 비면 매핑을 삭제한다."""
    from utils.hs_industry_map_store import upsert_entry

    try:
        return {
            "success": True,
            **upsert_entry(db, body.hs_code, body.industry_code, body.note),
        }
    except ValueError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        db.rollback()
        logger.error(f"hs-industry-map 저장 오류: {e}")
        raise HTTPException(status_code=500, detail="HS 업종 매핑 저장 실패")


@router.post("/indicators/trade/hs-industry-map/bulk")
def indicators_hs_industry_map_bulk(body: HsIndustryMapBulkRequest, db: Session = Depends(get_db)):
    """여러 HS 코드에 같은 업종 일괄 적용 (기본: 이미 입력된 코드는 건너뜀)."""
    from utils.hs_industry_map_store import bulk_set_industry

    try:
        return {
            "success": True,
            **bulk_set_industry(
                db, body.hs_codes, body.industry_code, overwrite=body.overwrite
            ),
        }
    except ValueError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        db.rollback()
        logger.error(f"hs-industry-map 일괄 저장 오류: {e}")
        raise HTTPException(status_code=500, detail="HS 업종 매핑 일괄 저장 실패")


@router.get("/indicators/trade/representative-stock")
def indicators_trade_representative_stock(
    grain: str,
    grain_key: str,
    db: Session = Depends(get_db),
):
    from utils.trade_representative_stock_store import get_mapping

    try:
        return {"success": True, "item": get_mapping(db, grain, grain_key)}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"대표종목 매핑 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="대표종목 매핑 조회 실패")


@router.put("/indicators/trade/representative-stock")
def indicators_trade_representative_stock_save(
    body: TradeRepresentativeStockRequest,
    db: Session = Depends(get_db),
):
    from utils.trade_representative_stock_store import save_mapping

    try:
        item = save_mapping(db, body.grain, body.grain_key, body.stock_code, body.stock_name)
        return {"success": True, "item": item}
    except ValueError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        db.rollback()
        logger.error(f"대표종목 매핑 저장 오류: {e}")
        raise HTTPException(status_code=500, detail="대표종목 매핑 저장 실패")


@router.delete("/indicators/trade/representative-stock")
def indicators_trade_representative_stock_delete(
    grain: str,
    grain_key: str,
    db: Session = Depends(get_db),
):
    from utils.trade_representative_stock_store import delete_mapping

    try:
        deleted = delete_mapping(db, grain, grain_key)
        return {"success": True, "deleted": deleted}
    except ValueError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        db.rollback()
        logger.error(f"대표종목 매핑 삭제 오류: {e}")
        raise HTTPException(status_code=500, detail="대표종목 매핑 삭제 실패")


@router.get("/indicators/trade/stock-monthly")
async def indicators_trade_stock_monthly(stock_code: str, bars: int = 36):
    """대표종목 그래프용 월봉 종가."""
    code = str(stock_code or "").strip()
    if not re.fullmatch(r"\d{6}", code):
        raise HTTPException(status_code=400, detail="종목코드는 숫자 6자리여야 합니다.")
    try:
        result = await get_fundamental_chart(code, interval="1MO", bars=bars)
        return {"success": True, "stock_code": code, "bars": result.get("bars") or []}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"대표종목 월봉 조회 오류 ({code}): {e}")
        raise HTTPException(status_code=500, detail="대표종목 월봉 조회 실패")


@router.get("/indicators/market-funds")
async def indicators_market_funds(force: bool = False):
    """투자자예탁금·신용융자 일별 추이 (금융투자협회, 백만원, 전 영업일 기준)."""
    try:
        from utils.market_funds import fetch_market_funds

        payload = await asyncio.to_thread(fetch_market_funds, force)
        return {"success": True, **payload}
    except Exception as e:
        logger.error(f"indicators market-funds 오류: {e}")
        raise HTTPException(status_code=502, detail="증시자금 조회 실패")


@router.get("/indicators/index-year")
async def indicators_index_year(force: bool = False):
    """코스피·코스닥 1년 일봉(날짜 포함). 증시자금 차트 오버레이용."""
    try:
        from utils.market_indices import fetch_index_year_points

        series = await asyncio.to_thread(
            fetch_index_year_points, ["kospi", "kosdaq"], force
        )
        return {"success": True, "series": series}
    except Exception as e:
        logger.error(f"indicators index-year 오류: {e}")
        raise HTTPException(status_code=502, detail="지수 일봉 조회 실패")


async def _attach_index_intraday_bars(payload: dict, date: str) -> None:
    """코스피·코스닥 카드에 해당일 15분봉(ka20005) 첨부 — 지수 카드 스파크를 일봉 대신 당일 분봉으로."""
    indices = payload.get("indices")
    if not isinstance(indices, list):
        return
    # market_indices 캐시가 같은 리스트를 공유하므로 복사 후 교체
    indices = [dict(it) if isinstance(it, dict) else it for it in indices]
    payload["indices"] = indices
    targets = [
        (i, it) for i, it in enumerate(indices)
        if isinstance(it, dict) and not it.get("closed") and it.get("key") in ("kospi", "kosdaq")
    ]
    if not targets:
        return

    async def _fetch(key: str):
        try:
            res = await kiwoom_api.get_index_intraday_chart_for_date(key, date, tic_scope="15")
            return res.get("bars") or []
        except Exception as e:
            logger.debug(f"지수 분봉 조회 실패({key} {date}): {e}")
            return []

    try:
        results = await asyncio.wait_for(
            asyncio.gather(*(_fetch(it["key"]) for _, it in targets)),
            timeout=12.0,
        )
    except asyncio.TimeoutError:
        logger.debug(f"지수 분봉 첨부 시간 초과({date})")
        return
    for (i, it), bars in zip(targets, results):
        if bars:
            row = dict(it)
            row["intraday_bars"] = bars
            indices[i] = row


@router.get("/market/indices")
async def market_indices_api(force: bool = False, date: Optional[str] = None):
    """주요 지수·코스피200 선물·국제유가 스냅샷. date=YYYY-MM-DD 이면 해당일 종가."""
    try:
        from utils.market_indices import fetch_market_indices, fetch_market_indices_for_date

        if date and date not in ("all", "this_week"):
            payload = await asyncio.to_thread(fetch_market_indices_for_date, date, force)
            await _attach_index_intraday_bars(payload, date)
        else:
            payload = await asyncio.to_thread(fetch_market_indices, force)
        return JSONResponse(content=payload, headers={"Cache-Control": "no-store"})
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"market indices 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="market indices 조회 실패")
