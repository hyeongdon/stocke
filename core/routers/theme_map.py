import logging
import asyncio
from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from typing import Optional
from core.models import get_db
from sqlalchemy.orm import Session
from pydantic import BaseModel
from core.config import Config
from utils.theme_map_store import (
    add_manual_stock_mapping,
    add_manual_stock_mappings_bulk,
    build_theme_source_cross_report,
    get_keywords_today_payload,
    get_stocks_by_keyword,
    get_stocks_by_tag,
    get_tags_by_stock,
    get_theme_batch_status,
    get_theme_tags,
    get_theme_universe_coverage,
    list_articles_by_keyword,
    list_articles_by_stock,
    parse_manual_theme_mapping_file,
    parse_manual_theme_mapping_text,
    refresh_theme_mapping_snapshot,
)
from core.app_context import kiwoom_api

logger = logging.getLogger(__name__)
router = APIRouter()


class ThemeManualMappingRequest(BaseModel):
    stock_code: str
    tag_name: str
    tag_type: str = "theme"
    stock_name: Optional[str] = None


class ThemeManualBulkRequest(BaseModel):
    text: str
    tag_type: str = "theme"


@router.post("/theme-map/refresh")
async def refresh_theme_map(
    top_n: int = 0,
    include_news_keywords: bool = False,
    include_kiwoom: bool = True,
    include_alphasquare: bool = True,
    alphasquare_only: bool = False,
    kiwoom_only: bool = False,
    fetch_reasons: bool = False,
):
    """네이버 테마 크롤 후(옵션) 키움·알파스퀘어 테마 스냅샷 갱신."""
    try:
        from utils.theme_map_store import (
            refresh_alphasquare_theme_mapping_snapshot,
            refresh_kiwoom_theme_mapping_snapshot,
        )

        for db in get_db():
            session: Session = db
            capped = top_n if top_n > 0 else 0
            if capped > 0:
                capped = min(max(capped, 1), 500)
            if kiwoom_only and alphasquare_only:
                raise HTTPException(
                    status_code=400,
                    detail="kiwoom_only 와 alphasquare_only 는 동시에 쓸 수 없습니다.",
                )
            reasons = bool(fetch_reasons) or bool(Config.ALPHASQUARE_FETCH_REASONS)
            if kiwoom_only:
                return refresh_kiwoom_theme_mapping_snapshot(session, top_n=capped)
            if alphasquare_only:
                return refresh_alphasquare_theme_mapping_snapshot(
                    session,
                    top_n=capped,
                    fetch_reasons=reasons,
                )
            # env OFF면 호출측이 true여도 스킵
            as_on = bool(include_alphasquare) and bool(Config.ALPHASQUARE_ENABLED)
            return refresh_theme_mapping_snapshot(
                session,
                top_n=capped,
                include_news_keywords=bool(include_news_keywords),
                include_kiwoom=bool(include_kiwoom),
                include_alphasquare=as_on,
                fetch_reasons=reasons if as_on else False,
            )
        raise HTTPException(status_code=500, detail="DB 연결 실패")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"theme-map refresh 오류: {e}")
        raise HTTPException(status_code=500, detail=f"theme-map refresh 실패: {e}")


@router.post("/theme-map/manual")
async def theme_map_manual_mapping(body: ThemeManualMappingRequest):
    """종목 ↔ 테마/키워드 수동 매핑 (source=manual)."""
    try:
        for db in get_db():
            session: Session = db
            result = add_manual_stock_mapping(
                session,
                stock_code=body.stock_code,
                tag_name=body.tag_name,
                tag_type=body.tag_type,
                stock_name=body.stock_name,
            )
            if not result.get("ok"):
                raise HTTPException(status_code=400, detail=result.get("error") or "수동 매핑 실패")
            return result
        raise HTTPException(status_code=500, detail="DB 연결 실패")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"theme-map manual 매핑 오류: {e}")
        raise HTTPException(status_code=500, detail="theme-map manual 매핑 실패")


@router.post("/theme-map/manual/bulk")
async def theme_map_manual_bulk(body: ThemeManualBulkRequest):
    """파이프(|) 구분 텍스트 일괄 수동 매핑.

    예::
      종목코드 | 테마
      000660 | 반도체,SK,
      005935 | 반도체,우선주
    """
    try:
        parsed = parse_manual_theme_mapping_text(body.text or "")
        if not parsed.get("rows"):
            raise HTTPException(
                status_code=400,
                detail={
                    "message": "저장할 행이 없습니다.",
                    "parse_errors": parsed.get("errors") or [],
                },
            )
        for db in get_db():
            session: Session = db
            saved = add_manual_stock_mappings_bulk(
                session,
                rows=parsed["rows"],
                tag_type=body.tag_type or "theme",
            )
            return {
                **saved,
                "parse_errors": parsed.get("errors") or [],
                "parsed_rows": parsed.get("row_count") or 0,
            }
        raise HTTPException(status_code=500, detail="DB 연결 실패")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"theme-map manual bulk 오류: {e}")
        raise HTTPException(status_code=500, detail="theme-map manual bulk 실패")


@router.post("/theme-map/manual/upload")
async def theme_map_manual_upload(
    file: UploadFile = File(...),
    tag_type: str = Form("theme"),
):
    """엑셀(.xlsx)/CSV/텍스트 파일로 수동 테마 매핑 업로드."""
    try:
        content = await file.read()
        if len(content) > 5 * 1024 * 1024:
            raise HTTPException(status_code=400, detail="파일은 5MB 이하만 가능합니다.")
        parsed = parse_manual_theme_mapping_file(file.filename or "upload.txt", content)
        if not parsed.get("rows"):
            raise HTTPException(
                status_code=400,
                detail={
                    "message": "저장할 행이 없습니다.",
                    "parse_errors": parsed.get("errors") or [],
                },
            )
        for db in get_db():
            session: Session = db
            saved = add_manual_stock_mappings_bulk(
                session,
                rows=parsed["rows"],
                tag_type=tag_type or "theme",
            )
            return {
                **saved,
                "filename": file.filename,
                "parse_errors": parsed.get("errors") or [],
                "parsed_rows": parsed.get("row_count") or 0,
            }
        raise HTTPException(status_code=500, detail="DB 연결 실패")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"theme-map manual upload 오류: {e}")
        raise HTTPException(status_code=500, detail="theme-map manual upload 실패")


@router.get("/theme-map/tags")
async def list_theme_map_tags(limit: int = 100, source: Optional[str] = None):
    """스파이크: 태그(테마) 목록. source=naver_theme|kiwoom_theme|alphasquare_theme|manual."""
    try:
        for db in get_db():
            session: Session = db
            return {"items": get_theme_tags(session, limit=limit, source=source)}
        raise HTTPException(status_code=500, detail="DB 연결 실패")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"theme-map tags 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="theme-map tags 조회 실패")


@router.get("/theme-map/stocks/{stock_code}/tags")
async def list_tags_by_stock(stock_code: str, limit: int = 50):
    """스파이크: 종목 → 태그."""
    try:
        for db in get_db():
            session: Session = db
            return {"stock_code": stock_code, "items": get_tags_by_stock(session, stock_code, limit=limit)}
        raise HTTPException(status_code=500, detail="DB 연결 실패")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"theme-map stock->tags 조회 오류 ({stock_code}): {e}")
        raise HTTPException(status_code=500, detail="theme-map stock->tags 조회 실패")


@router.get("/theme-map/stocks/{stock_code}/articles")
async def list_articles_by_stock_api(
    stock_code: str,
    limit: int = 50,
    biz_date: Optional[str] = None,
):
    """스파이크: 종목 → 근거 기사(tag_articles)."""
    try:
        from datetime import datetime as dt

        parsed_biz = None
        if biz_date:
            parsed_biz = dt.strptime(biz_date.strip()[:10], "%Y-%m-%d").date()

        for db in get_db():
            session: Session = db
            items = list_articles_by_stock(session, stock_code, biz_date=parsed_biz, limit=limit)
            return {"stock_code": stock_code, "items": items}
        raise HTTPException(status_code=500, detail="DB 연결 실패")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"theme-map stock->articles 조회 오류 ({stock_code}): {e}")
        raise HTTPException(status_code=500, detail="theme-map stock->articles 조회 실패")


@router.get("/theme-map/tags/{tag_id}/stocks")
async def list_stocks_by_tag_id(tag_id: int, limit: int = 200):
    """스파이크: 태그 → 종목."""
    try:
        for db in get_db():
            session: Session = db
            return {"tag_id": tag_id, "items": get_stocks_by_tag(session, tag_id, limit=limit)}
        raise HTTPException(status_code=500, detail="DB 연결 실패")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"theme-map tag->stocks 조회 오류 ({tag_id}): {e}")
        raise HTTPException(status_code=500, detail="theme-map tag->stocks 조회 실패")


@router.get("/theme-map/keywords/today")
async def list_keywords_today(limit: int = 20):
    """스파이크: 오늘의 키워드 TOP."""
    try:
        for db in get_db():
            session: Session = db
            return get_keywords_today_payload(session, limit=limit)
        raise HTTPException(status_code=500, detail="DB 연결 실패")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"theme-map keywords 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="theme-map keywords 조회 실패")


@router.get("/theme-map/coverage")
async def theme_map_coverage(
    market: str = "all",
    gap: str = "any",
    q: str = "",
    limit: int = 200,
    offset: int = 0,
):
    """코스피/코스닥 전체 종목 대비 테마·키워드 매핑 커버리지."""
    try:
        def _fetch():
            for db in get_db():
                session: Session = db
                return get_theme_universe_coverage(
                    session,
                    market=market,
                    gap=gap,
                    q=q,
                    limit=min(max(limit, 1), 500),
                    offset=max(offset, 0),
                )
            return None

        result = await asyncio.to_thread(_fetch)
        if result is None:
            raise HTTPException(status_code=500, detail="DB 연결 실패")
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"theme-map coverage 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="theme-map coverage 조회 실패")


@router.get("/theme-map/batch-status")
async def theme_map_batch_status():
    """테마/뉴스 배치 현황 요약."""
    try:
        def _fetch():
            for db in get_db():
                session: Session = db
                return get_theme_batch_status(session)
            return None

        result = await asyncio.to_thread(_fetch)
        if result is None:
            raise HTTPException(status_code=500, detail="DB 연결 실패")
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"theme-map batch-status 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="theme-map batch-status 조회 실패")


@router.get("/theme-map/source-cross")
async def theme_map_source_cross(biz_date: Optional[str] = None):
    """네이버·키움·알파스퀘어 테마 소스 교차 커버리지 리포트."""
    try:
        from datetime import date as _date

        parsed = None
        if biz_date:
            try:
                parsed = _date.fromisoformat(str(biz_date)[:10])
            except ValueError:
                raise HTTPException(status_code=400, detail="biz_date 형식: YYYY-MM-DD")

        def _fetch():
            for db in get_db():
                return build_theme_source_cross_report(db, biz_date=parsed)
            return None

        result = await asyncio.to_thread(_fetch)
        if result is None:
            raise HTTPException(status_code=500, detail="DB 연결 실패")
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"theme-map source-cross 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="theme-map source-cross 조회 실패")


@router.get("/theme-map/keywords/{keyword}/stocks")
async def list_stocks_by_keyword(keyword: str, limit: int = 200):
    """스파이크: 키워드 → 종목."""
    try:
        for db in get_db():
            session: Session = db
            return {"keyword": keyword, "items": get_stocks_by_keyword(session, keyword, limit=limit)}
        raise HTTPException(status_code=500, detail="DB 연결 실패")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"theme-map keyword->stocks 조회 오류 ({keyword}): {e}")
        raise HTTPException(status_code=500, detail="theme-map keyword->stocks 조회 실패")


@router.get("/theme-map/keywords/{keyword}/articles")
async def list_articles_by_keyword_api(
    keyword: str,
    limit: int = 50,
    biz_date: Optional[str] = None,
):
    """스파이크: 키워드 → 근거 기사(tag_articles)."""
    try:
        from datetime import datetime as dt

        parsed_biz = None
        if biz_date:
            parsed_biz = dt.strptime(biz_date.strip()[:10], "%Y-%m-%d").date()

        for db in get_db():
            session: Session = db
            items = list_articles_by_keyword(session, keyword, biz_date=parsed_biz, limit=limit)
            return {"keyword": keyword, "items": items}
        raise HTTPException(status_code=500, detail="DB 연결 실패")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"theme-map keyword->articles 조회 오류 ({keyword}): {e}")
        raise HTTPException(status_code=500, detail="theme-map keyword->articles 조회 실패")


@router.get("/tags")
async def list_tags_api(limit: int = 100):
    """Phase 1: 태그 목록 API."""
    return await list_theme_map_tags(limit=limit)


@router.get("/tags/{tag_id}/stocks")
async def list_tag_stocks_api(tag_id: int, limit: int = 200):
    """Phase 1: 태그 → 종목 API."""
    return await list_stocks_by_tag_id(tag_id=tag_id, limit=limit)


@router.get("/stocks/{stock_code}/tags")
async def list_stock_tags_api(stock_code: str, limit: int = 50):
    """Phase 1: 종목 → 태그 API."""
    return await list_tags_by_stock(stock_code=stock_code, limit=limit)


@router.get("/keywords/today")
async def list_keywords_today_api(limit: int = 20):
    """Phase 1: 오늘의 키워드 API."""
    return await list_keywords_today(limit=limit)


@router.get("/themes/trade-amount-map")
async def themes_trade_amount_map_api(
    rebuild: bool = False,
    top_n: int = 0,
    stock_limit: int = 0,
    sort_by: str = "trade_amount",
):
    """거래대금순 종목 + 테마맵 합산 → 테마별 대금 상위 (대시보드 맵용).

    기본 15분 캐시. rebuild=1이면 키움 재조회.
    """
    try:
        from core.config import Config
        from utils.theme_trade_flow import get_theme_trade_flow

        tn = int(top_n) if top_n and top_n > 0 else int(Config.THEME_FLOW_TOP_N or 40)
        sl = (
            int(stock_limit)
            if stock_limit and stock_limit > 0
            else int(Config.THEME_FLOW_STOCK_LIMIT or 300)
        )
        cache_sec = int(Config.THEME_FLOW_CACHE_SEC or 900)
        sort_mode = "change_rate" if str(sort_by).strip().lower() == "change_rate" else "trade_amount"
        return await get_theme_trade_flow(
            kiwoom_api,
            rebuild=bool(rebuild),
            stock_limit=max(1, min(sl, 500)),
            top_n=max(1, min(tn, 200)),
            cache_sec=max(60, cache_sec),
            sort_by=sort_mode,
            get_db=get_db,
        )
    except Exception as e:
        logger.error(f"themes trade-amount-map 오류: {e}")
        return {
            "success": False,
            "error": str(e) or "테마 대금 맵 조회 실패",
            "items": [],
        }


@router.get("/keywords/{keyword}/stocks")
async def list_keyword_stocks_api(keyword: str, limit: int = 200):
    """Phase 1: 키워드 → 종목 API."""
    return await list_stocks_by_keyword(keyword=keyword, limit=limit)


@router.get("/stocks/{stock_code}/articles")
async def list_stock_articles_api(
    stock_code: str,
    limit: int = 50,
    biz_date: Optional[str] = None,
):
    """Phase 1.6: 종목 → 근거 기사 API."""
    return await list_articles_by_stock_api(stock_code=stock_code, limit=limit, biz_date=biz_date)


@router.get("/keywords/{keyword}/articles")
async def list_keyword_articles_api(
    keyword: str,
    limit: int = 50,
    biz_date: Optional[str] = None,
):
    """Phase 1.6: 키워드 → 근거 기사 API."""
    return await list_articles_by_keyword_api(keyword=keyword, limit=limit, biz_date=biz_date)
