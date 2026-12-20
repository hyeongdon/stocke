import logging
from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from typing import Optional
from datetime import datetime
from core.models import AutoTradeCondition, get_db
from sqlalchemy.orm import Session
from pydantic import BaseModel
from core.app_context import kiwoom_api

logger = logging.getLogger(__name__)
router = APIRouter()


class ToggleConditionRequest(BaseModel):
    condition_name: str
    is_enabled: bool


def _sync_condition_api_ids(session: Session, conditions_data: list) -> None:
    """키움 조건식 목록의 API ID를 DB에 저장 (모니터링/동기화 시 CNSRLST 재조회 방지)."""
    for i, condition_data in enumerate(conditions_data):
        name = condition_data.get("condition_name", f"조건식_{i + 1}")
        api_id = str(condition_data.get("condition_id", str(i)))
        row = session.query(AutoTradeCondition).filter(
            AutoTradeCondition.condition_name == name
        ).first()
        if row is None:
            session.add(AutoTradeCondition(
                condition_name=name,
                api_condition_id=api_id,
                is_enabled=False,
                updated_at=datetime.utcnow(),
            ))
        elif row.api_condition_id != api_id:
            row.api_condition_id = api_id
            row.updated_at = datetime.utcnow()
    session.commit()

@router.post("/conditions/toggle")
async def toggle_condition(req: ToggleConditionRequest):
    try:
        for db in get_db():
            session: Session = db
            row = session.query(AutoTradeCondition).filter(AutoTradeCondition.condition_name == req.condition_name).first()
            if row is None:
                row = AutoTradeCondition(condition_name=req.condition_name, is_enabled=req.is_enabled, updated_at=datetime.utcnow())
                session.add(row)
            else:
                row.is_enabled = req.is_enabled
                row.updated_at = datetime.utcnow()
            session.commit()
        return {"condition_name": req.condition_name, "is_enabled": req.is_enabled}
    except Exception as e:
        logger.error(f"조건식 토글 실패: {e}")
        raise HTTPException(status_code=500, detail="조건식 토글 실패")


@router.get("/conditions/")
async def get_conditions():
    """조건식 목록 조회 (키움 API)"""
    try:
        logger.debug("키움 API를 통한 조건식 목록 조회 시작")
        
        # 키움 API를 통해 조건식 목록 조회 (WebSocket 방식)
        conditions_data = await kiwoom_api.get_condition_list_websocket()
        logger.debug(f"키움 API에서 조건식 개수: {len(conditions_data) if conditions_data else 0}")

        if not conditions_data:
            logger.debug("키움 API에서 조건식이 없습니다.")
            return JSONResponse(content=[], media_type="application/json; charset=utf-8")

        # DB의 자동매매 활성화 상태 로드 + API ID 동기화
        enabled_map = {}
        for db in get_db():
            session: Session = db
            _sync_condition_api_ids(session, conditions_data)
            rows = session.query(AutoTradeCondition).all()
            enabled_map = {row.condition_name: bool(row.is_enabled) for row in rows}
            break

        # 키움 API 응답을 ConditionResponse 형태로 변환 (+ is_enabled 병합)
        conditions = []
        for i, condition_data in enumerate(conditions_data):
            # 키움 API 응답 형태에 따라 조정 필요
            condition = {
                "id": i + 1,  # UI에서 사용할 순서 ID (1부터 시작)
                "api_id": condition_data.get('condition_id', str(i)),  # 키움 API의 실제 조건식 ID
                "condition_name": condition_data.get('condition_name', f'조건식_{i+1}'),
                "condition_expression": condition_data.get('expression', ''),
                "is_active": True,
                "is_enabled": enabled_map.get(condition_data.get('condition_name', f'조건식_{i+1}'), False),
                "created_at": datetime.utcnow().isoformat(),
                "updated_at": datetime.utcnow().isoformat()
            }
            conditions.append(condition)
            logger.debug(f"조건식: {condition['condition_name']} (ID: {condition['id']}, API ID: {condition['api_id']})")
        
        return JSONResponse(content=conditions, media_type="application/json; charset=utf-8")
    except Exception as e:
        logger.error(f"키움 API 조건식 목록 조회 오류: {e}")
        logger.error(f"오류 타입: {type(e).__name__}")
        import traceback
        logger.error(f"스택 트레이스: {traceback.format_exc()}")
        raise HTTPException(status_code=500, detail="키움 API 조건식 목록 조회 중 오류가 발생했습니다.")

# 조건식 상세 조회는 키움 API를 통해 처리됨

@router.get("/conditions/{condition_id}/stocks")
async def get_condition_stocks(condition_id: int, condition_name: Optional[str] = None):
    """조건식으로 종목 목록 조회 (수동 호출 전용)"""
    logger.info(f"🌐 [API] /conditions/{condition_id}/stocks 엔드포인트 호출됨")
    try:
        logger.debug(f"조건식 종목 조회 시작: condition_id={condition_id}, name={condition_name}")

        condition_api_id = None
        resolved_name = condition_name

        if condition_name:
            from utils.screener_targets import resolve_condition_ids

            live_ids, _ = await resolve_condition_ids(kiwoom_api, [condition_name])
            condition_api_id = live_ids.get(condition_name)

        if not condition_api_id:
            conditions_data = await kiwoom_api.get_condition_list_websocket()
            if not conditions_data:
                raise HTTPException(status_code=404, detail="조건식 목록을 가져올 수 없습니다.")
            condition_index = condition_id - 1
            if condition_index < 0 or condition_index >= len(conditions_data):
                raise HTTPException(status_code=404, detail="해당 조건식을 찾을 수 없습니다.")
            condition_info = conditions_data[condition_index]
            resolved_name = condition_info.get("condition_name", f"조건식_{condition_id}")
            condition_api_id = condition_info.get("condition_id", str(condition_index))
            for db in get_db():
                session: Session = db
                _sync_condition_api_ids(session, conditions_data)
                break

        logger.info(f"🌐 [API] 조건식 검색 시작: {resolved_name} (API ID: {condition_api_id})")
        stocks_data = await kiwoom_api.search_condition_stocks(condition_api_id, resolved_name)

        if not stocks_data:
            logger.info(f"🌐 [API] 조건식 '{resolved_name}'에 해당하는 종목이 없습니다.")
            return JSONResponse(
                content={
                    "condition_id": condition_id,
                    "condition_name": resolved_name,
                    "stocks": [],
                    "total_count": 0,
                },
                media_type="application/json; charset=utf-8",
            )

        response_data = {
            "condition_id": condition_id,
            "condition_name": resolved_name,
            "stocks": stocks_data,
            "total_count": len(stocks_data),
        }
        logger.info(f"🌐 [API] 조건식 종목 조회 완료: {resolved_name}, 종목 수: {len(stocks_data)}개")

        print(f"\n=== 조건식: {resolved_name} ===\n")
        print(f"총 {len(stocks_data)}개 종목")
        print("-" * 80)
        print(f"{'순번':<4} {'종목코드':<8} {'종목명':<20} {'현재가':<10} {'등락률':<8}")
        print("-" * 80)
        for i, stock in enumerate(stocks_data, 1):
            print(
                f"{i:<4} {stock.get('stock_code', ''):<8} {stock.get('stock_name', ''):<20} "
                f"{stock.get('current_price', ''):<10} {stock.get('change_rate', ''):<8}"
            )
        print("-" * 80)
        print(f"총 {len(stocks_data)}개 종목 조회 완료\n")

        return JSONResponse(content=response_data, media_type="application/json; charset=utf-8")

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"🌐 [API] 조건식 종목 조회 오류: {e}")
        logger.error(f"오류 타입: {type(e).__name__}")
        import traceback
        logger.error(f"스택 트레이스: {traceback.format_exc()}")
        raise HTTPException(status_code=500, detail="조건식 종목 조회 중 오류가 발생했습니다.")
