import logging
import asyncio
import httpx
import re
from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from typing import Optional
from datetime import datetime
from core.models import get_db
from sqlalchemy.orm import Session
from utils.datetime_kst import kst_now_iso
from core.app_context import config, discussion_crawler, kiwoom_api

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("/stocks/{stock_code}/chart")
async def get_stock_chart(stock_code: str, period: str = "1D"):
    """종목 차트 데이터 조회"""
    try:
        logger.info(f"차트 데이터 요청: {stock_code}, 기간: {period}")
        
        # 키움 API에서 차트 데이터 조회
        chart_data = await kiwoom_api.get_stock_chart_data(stock_code, period)
        
        if not chart_data:
            raise HTTPException(status_code=404, detail="차트 데이터를 찾을 수 없습니다.")
        
        return JSONResponse(content={
            "stock_code": stock_code,
            "period": period,
            "chart_data": chart_data
        }, media_type="application/json; charset=utf-8")
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"차트 데이터 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="차트 데이터 조회 중 오류가 발생했습니다.")


@router.get("/stocks/{stock_code}/news")
async def get_stock_news(stock_code: str, stock_name: str = None):
    """
    네이버 뉴스 검색 API를 사용하여 종목 관련 뉴스 조회
    """
    try:
        # API 키 확인 - 없으면 조용히 빈 결과 반환
        if not config.NAVER_CLIENT_ID or not config.NAVER_CLIENT_SECRET:
            return {
                "items": [],
                "total": 0,
                "start": 1,
                "display": 0
            }
        
        # 검색 쿼리 생성
        query = stock_name if stock_name else stock_code
        
        # 네이버 뉴스 검색 API 호출
        headers = {
            "X-Naver-Client-Id": config.NAVER_CLIENT_ID,
            "X-Naver-Client-Secret": config.NAVER_CLIENT_SECRET
        }
        
        params = {
            "query": f"{query} 주식",
            "display": 10,
            "start": 1,
            "sort": "date"
        }
        
        async with httpx.AsyncClient() as client:
            response = await client.get(
                config.NAVER_NEWS_API_URL,
                headers=headers,
                params=params,
                timeout=10.0
            )
            
        if response.status_code != 200:
            return {
                "items": [],
                "total": 0,
                "start": 1,
                "display": 0
            }
            
        news_data = response.json()
        
        # HTML 태그 제거
        if "items" in news_data:
            for item in news_data["items"]:
                item["title"] = re.sub(r'<[^>]+>', '', item["title"])
                item["description"] = re.sub(r'<[^>]+>', '', item["description"])
                
                if "pubDate" in item:
                    try:
                        pub_date = datetime.strptime(item["pubDate"], "%a, %d %b %Y %H:%M:%S %z")
                        item["pubDate"] = pub_date.strftime("%Y-%m-%d %H:%M")
                    except:
                        pass
        
        return news_data
        
    except Exception as e:
        # 에러 발생시에도 조용히 빈 결과 반환
        return {
            "items": [],
            "total": 0,
            "start": 1,
            "display": 0
        }

@router.get("/stocks/{stock_code}/discussions")
async def get_stock_discussions(stock_code: str, page: int = 1, max_pages: int = 2):
    """
    네이버 종목토론방에서 토론 글 조회
    """
    try:
        logger.info(f"🌐 [API] 종목토론 조회 시작 - 종목코드: {stock_code}, 페이지: {page}")
        
        # 네이버 토론 크롤링 (당일 글만, 최대 2페이지)
        discussions = discussion_crawler.crawl_discussion_posts(
            stock_code=stock_code,
            page=page,
            max_pages=max_pages,
            today_only=True
        )
        
        logger.info(f"🌐 [API] 종목토론 조회 완료 - {len(discussions)}개 글")
        
        return {
            "stock_code": stock_code,
            "discussions": discussions,
            "total_count": len(discussions),
            "page": page,
            "max_pages": max_pages
        }
        
    except Exception as e:
        logger.error(f"🌐 [API] 종목토론 조회 오류: {e}")
        return {
            "stock_code": stock_code,
            "discussions": [],
            "total_count": 0,
            "page": page,
            "max_pages": max_pages,
            "error": str(e)
        }

@router.get("/stocks/{stock_code}/info")
async def get_stock_info(stock_code: str, stock_name: str = None):
    """
    종목의 뉴스와 토론 글을 함께 조회
    """
    try:
        logger.info(f"🌐 [API] 종목 정보 조회 시작 - 종목코드: {stock_code}, 종목명: {stock_name}")
        
        # 뉴스와 토론 글을 병렬로 조회
        import asyncio
        
        # 뉴스 조회
        news_task = get_stock_news(stock_code, stock_name)
        
        # 토론 글 조회
        discussions_task = get_stock_discussions(stock_code, page=1, max_pages=2)
        
        # 병렬 실행
        news_data, discussions_data = await asyncio.gather(
            news_task,
            discussions_task,
            return_exceptions=True
        )
        
        # 예외 처리
        if isinstance(news_data, Exception):
            logger.error(f"뉴스 조회 오류: {news_data}")
            news_data = {"items": [], "total": 0, "start": 1, "display": 0}
            
        if isinstance(discussions_data, Exception):
            logger.error(f"토론 조회 오류: {discussions_data}")
            discussions_data = {"discussions": [], "total_count": 0}
        
        result = {
            "stock_code": stock_code,
            "stock_name": stock_name,
            "news": news_data,
            "discussions": discussions_data,
            "timestamp": kst_now_iso()
        }
        
        logger.info(f"🌐 [API] 종목 정보 조회 완료 - 뉴스: {len(news_data.get('items', []))}개, 토론: {len(discussions_data.get('discussions', []))}개")
        
        return result
        
    except Exception as e:
        logger.error(f"🌐 [API] 종목 정보 조회 오류: {e}")
        return {
            "stock_code": stock_code,
            "stock_name": stock_name,
            "news": {"items": [], "total": 0, "start": 1, "display": 0},
            "discussions": {"discussions": [], "total_count": 0},
            "error": str(e),
            "timestamp": kst_now_iso()
        }

@router.get("/stocks/{stock_code}/snapshot")
async def get_stock_snapshot(stock_code: str, include_debug: bool = False):
    """현재가/전일대비/등락률/거래량 + 10호가 스냅샷 조회."""
    try:
        logger.info(f"🌐 [API] 종목 스냅샷 조회 시작 - 종목코드: {stock_code}, include_debug={include_debug}")
        result = await kiwoom_api.get_stock_snapshot(stock_code)
        if not result.get("success"):
            logger.warning(f"🌐 [API] 종목 스냅샷 실패 - 종목코드: {stock_code}, reason={result.get('error')}")
            return {
                "success": False,
                "message": result.get("error", "snapshot lookup failed"),
                "stock_code": stock_code,
                "timestamp": kst_now_iso(),
            }

        snapshot = result.get("snapshot", {})
        response_payload = {
            "success": True,
            "stock_code": snapshot.get("stock_code", stock_code),
            "stock_name": snapshot.get("stock_name", ""),
            "current_price": snapshot.get("current_price", 0),
            "price_diff": snapshot.get("price_diff", 0),
            "change_rate": snapshot.get("change_rate", "0"),
            "volume": snapshot.get("volume", 0),
            "orderbook_time": snapshot.get("orderbook_time", ""),
            "orderbook": snapshot.get("orderbook", []),
            "orderbook_live": snapshot.get("orderbook_live", True),
            "warnings": snapshot.get("warnings", []),
            "timestamp": kst_now_iso(),
        }
        if include_debug:
            response_payload["debug"] = {
                "raw_basic": snapshot.get("raw_basic", {}),
                "raw_quote": snapshot.get("raw_quote", {}),
            }
        logger.info(
            f"🌐 [API] 종목 스냅샷 완료 - code={stock_code}, "
            f"price={response_payload['current_price']}, volume={response_payload['volume']}, "
            f"orderbook_rows={len(response_payload['orderbook'])}, warnings={response_payload['warnings']}"
        )
        return response_payload
    except Exception as e:
        logger.error(f"🌐 [API] 종목 스냅샷 조회 오류: {e}")
        return {
            "success": False,
            "message": f"snapshot endpoint error: {str(e)}",
            "stock_code": stock_code,
            "timestamp": kst_now_iso(),
        }

@router.get("/stocks/{stock_code}/investor-history")
async def get_stock_investor_history(stock_code: str, days: int = 20):
    """종목별 최근 거래일 외국인·기관 순매매 내역."""
    if days < 1 or days > 60:
        raise HTTPException(status_code=400, detail="days는 1~60 사이여야 합니다.")
    try:
        result = await kiwoom_api.get_stock_institution_foreign_history(
            stock_code, days=days
        )
        if not result.get("success"):
            logger.warning(
                f"종목별 수급 조회 실패 - stock_code={stock_code}, "
                f"reason={result.get('error')}"
            )
            raise HTTPException(
                status_code=502,
                detail=result.get("error") or "종목별 수급 조회 실패",
            )
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"종목별 수급 조회 오류 - stock_code={stock_code}: {e}")
        raise HTTPException(status_code=500, detail="종목별 수급 조회 오류")

@router.get("/stocks/surge")
async def get_surge_stocks(
    min_change_rate: float = 5.0,  # 최소 등락률 (%)
    min_volume_ratio: float = 2.0,  # 최소 거래량 비율 (전일 대비)
    min_price: int = 1000,  # 최소 주가 (페니주식 제외)
    limit: int = 50,  # 최대 조회 개수
    condition_id: Optional[str] = None,  # 조건식 ID (선택)
    use_chart_data: bool = False  # 차트 데이터 사용 여부
):
    """
    급등 종목 조회
    
    - min_change_rate: 최소 등락률 (%)
    - min_volume_ratio: 최소 거래량 비율 (전일 대비, 예: 2.0 = 2배)
    - min_price: 최소 주가 (원)
    - limit: 최대 조회 개수
    - condition_id: 조건식 ID (지정 시 조건식 검색 사용)
    - use_chart_data: True면 차트 데이터 기반 조회 (관심종목 대상)
    """
    try:
        logger.info(f"🚀 [SURGE] 급등 종목 조회 시작 - 등락률>={min_change_rate}%, 거래량>={min_volume_ratio}배")
        
        surge_stocks = []
        
        # 방법 1: 조건식 기반 조회 (가장 효율적)
        if condition_id:
            logger.info(f"🚀 [SURGE] 조건식 기반 조회: {condition_id}")
            stocks = await kiwoom_api.search_condition_stocks(
                condition_id=condition_id,
                condition_name="급등종목"
            )
            
            for stock in stocks:
                try:
                    change_rate = float(stock.get('change_rate', 0))
                    volume = int(stock.get('volume', 0))
                    current_price = int(stock.get('current_price', 0))
                    
                    # 기본 필터링
                    if (change_rate >= min_change_rate and 
                        current_price >= min_price):
                        surge_stocks.append({
                            'stock_code': stock.get('stock_code'),
                            'stock_name': stock.get('stock_name'),
                            'current_price': current_price,
                            'prev_close': int(stock.get('prev_close', 0)),
                            'change_rate': change_rate,
                            'volume': volume,
                            'price_diff': current_price - int(stock.get('prev_close', 0))
                        })
                except (ValueError, TypeError) as e:
                    logger.warning(f"🚀 [SURGE] 종목 데이터 파싱 오류: {e}")
                    continue
        
        # 방법 2: 차트 데이터 기반 조회 (관심종목 대상)
        elif use_chart_data:
            logger.info(f"🚀 [SURGE] 차트 데이터 기반 조회 (관심종목)")
            
            # 관심종목 목록 조회
            watchlist = []
            for db in get_db():
                session: Session = db
                from core.models import WatchlistStock
                watchlist_stocks = session.query(WatchlistStock).filter(
                    WatchlistStock.is_active == True
                ).limit(100).all()  # 최대 100개 종목만 조회 (API 제한 고려)
                watchlist = [stock.stock_code for stock in watchlist_stocks]
                break
            
            if not watchlist:
                logger.warning("🚀 [SURGE] 관심종목이 없습니다")
                return {
                    "stocks": [],
                    "total": 0,
                    "message": "관심종목이 없습니다"
                }
            
            logger.info(f"🚀 [SURGE] 관심종목 {len(watchlist)}개 조회 시작")
            
            # 각 종목의 최근 일봉 데이터 조회
            for idx, stock_code in enumerate(watchlist, 1):
                try:
                    # API 제한 고려: 5초마다 1개 종목 조회
                    if idx > 1:
                        await asyncio.sleep(5)
                    
                    chart_data = await kiwoom_api.get_stock_chart_data(stock_code, "1D")
                    
                    if not chart_data or len(chart_data) < 2:
                        continue
                    
                    # 최근 2일 데이터
                    today = chart_data[-1]
                    yesterday = chart_data[-2]
                    
                    current_price = int(today.get('close', 0))
                    prev_close = int(yesterday.get('close', 0))
                    today_volume = int(today.get('volume', 0))
                    yesterday_volume = int(yesterday.get('volume', 0))
                    
                    if prev_close == 0:
                        continue
                    
                    # 등락률 계산
                    change_rate = ((current_price - prev_close) / prev_close) * 100
                    
                    # 거래량 증가율 계산
                    volume_ratio = today_volume / yesterday_volume if yesterday_volume > 0 else 0
                    
                    # 급등 조건 확인
                    if (change_rate >= min_change_rate and 
                        volume_ratio >= min_volume_ratio and
                        current_price >= min_price):
                        
                        # 종목명 조회
                        stock_name = stock_code
                        for db in get_db():
                            session: Session = db
                            from core.models import WatchlistStock
                            watchlist_stock = session.query(WatchlistStock).filter(
                                WatchlistStock.stock_code == stock_code
                            ).first()
                            if watchlist_stock:
                                stock_name = watchlist_stock.stock_name
                            break
                        
                        surge_stocks.append({
                            'stock_code': stock_code,
                            'stock_name': stock_name,
                            'current_price': current_price,
                            'prev_close': prev_close,
                            'change_rate': round(change_rate, 2),
                            'volume': today_volume,
                            'volume_ratio': round(volume_ratio, 2),
                            'price_diff': current_price - prev_close
                        })
                        
                except Exception as e:
                    logger.warning(f"🚀 [SURGE] {stock_code} 조회 오류: {e}")
                    continue
        
        # 방법 3: 기본 조회 (조건식 없을 경우 빈 결과)
        else:
            logger.warning("🚀 [SURGE] 조건식 ID가 지정되지 않았습니다. condition_id 파라미터를 지정하거나 use_chart_data=true를 사용하세요.")
            return {
                "stocks": [],
                "total": 0,
                "message": "조건식 ID를 지정하거나 use_chart_data=true를 사용하세요"
            }
        
        # 등락률 기준 내림차순 정렬
        surge_stocks.sort(key=lambda x: x['change_rate'], reverse=True)
        
        # limit 적용
        surge_stocks = surge_stocks[:limit]
        
        logger.info(f"🚀 [SURGE] 급등 종목 {len(surge_stocks)}개 발견")
        
        return {
            "stocks": surge_stocks,
            "total": len(surge_stocks),
            "criteria": {
                "min_change_rate": min_change_rate,
                "min_volume_ratio": min_volume_ratio,
                "min_price": min_price
            }
        }
        
    except Exception as e:
        logger.error(f"🚀 [SURGE] 급등 종목 조회 오류: {e}")
        import traceback
        logger.error(traceback.format_exc())
        raise HTTPException(status_code=500, detail=f"급등 종목 조회 중 오류가 발생했습니다: {str(e)}")
