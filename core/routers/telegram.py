import logging
from fastapi import APIRouter, HTTPException, Request
from typing import List
from pydantic import BaseModel, Field
from core.config import Config
from core.app_context import kiwoom_api

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("/telegram/status")
async def telegram_status():
    """텔레그램 알림 설정 상태 조회"""
    from notifications.telegram_notifier import TelegramNotifier
    from utils.notification_registry import (
        list_recent_notification_deliveries,
        list_registered_notifications,
    )
    from utils.market_hours import telegram_market_alert_block_reason, telegram_market_alert_allowed
    notifier = TelegramNotifier()
    chat_id = Config.TELEGRAM_CHAT_ID or ""
    masked = (chat_id[:3] + "***" + chat_id[-2:]) if len(chat_id) > 5 else ("***" if chat_id else "")
    return {
        "configured": notifier.is_configured(),
        "chat_id_masked": masked,
        "condition_filter": Config.TELEGRAM_ALERT_CONDITION_NAMES,
        "interval": Config.TELEGRAM_ALERT_INTERVAL,
        "max_stocks": Config.TELEGRAM_ALERT_MAX_STOCKS,
        "market_hours_only": Config.TELEGRAM_ALERT_MARKET_HOURS_ONLY,
        "alert_allowed_now": telegram_market_alert_allowed(),
        "alert_block_reason": telegram_market_alert_block_reason(),
        "notifications": list_registered_notifications(),
        "recent_deliveries": list_recent_notification_deliveries(50),
        "condition_alert_configs": _list_condition_alert_configs(),
    }


def _list_condition_alert_configs():
    from utils.condition_alert_scheduler import list_condition_alert_configs

    return list_condition_alert_configs()


class ConditionAlertConfigRequest(BaseModel):
    name: str
    condition_names: List[str]
    interval_seconds: int
    is_intraday: bool = True
    is_enabled: bool = False


def _save_condition_alert_config(config_id, request: ConditionAlertConfigRequest):
    from utils.condition_alert_scheduler import save_condition_alert_config

    try:
        return save_condition_alert_config(
            config_id,
            request.name,
            request.condition_names,
            request.interval_seconds,
            request.is_enabled,
            request.is_intraday,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/telegram/condition-alerts")
async def get_condition_alert_configs():
    return {"items": _list_condition_alert_configs()}


@router.post("/telegram/condition-alerts")
async def create_condition_alert_config(request: ConditionAlertConfigRequest):
    return _save_condition_alert_config(None, request)


@router.put("/telegram/condition-alerts/{config_id}")
async def update_condition_alert_config(
    config_id: int,
    request: ConditionAlertConfigRequest,
):
    return _save_condition_alert_config(config_id, request)


@router.delete("/telegram/condition-alerts/{config_id}")
async def remove_condition_alert_config(config_id: int):
    from utils.condition_alert_scheduler import delete_condition_alert_config

    if not delete_condition_alert_config(config_id):
        raise HTTPException(status_code=404, detail="조건식 알림 설정을 찾을 수 없습니다.")
    return {"success": True}


@router.post("/telegram/condition-alerts/{config_id}/run")
async def run_condition_alert_config_now(config_id: int, request: Request):
    scheduler = getattr(request.app.state, "condition_alert_scheduler", None)
    if scheduler is None:
        raise HTTPException(status_code=503, detail="조건식 알림 스케줄러가 준비되지 않았습니다.")
    try:
        return await scheduler.run_config(config_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("조건식 알림 즉시 실행 실패 (config_id=%s)", config_id)
        raise HTTPException(status_code=500, detail="조건식 알림 실행 중 오류가 발생했습니다.") from exc


@router.post("/telegram/send-now")
async def telegram_send_now():
    """조건식 조회 결과를 지금 즉시 텔레그램으로 전송"""
    try:
        from notifications.telegram_notifier import TelegramNotifier
        from notifications.condition_alert import send_condition_alert

        notifier = TelegramNotifier()
        if not notifier.is_configured():
            return {"success": False, "message": "텔레그램 설정이 없습니다. .env의 TELEGRAM_BOT_TOKEN/CHAT_ID를 확인하세요."}

        names = Config.TELEGRAM_ALERT_CONDITION_NAMES or None
        result = await send_condition_alert(
            kiwoom_api,
            notifier,
            names=names,
            skip_market_hours_check=True,
            notification_key="condition.manual",
        )
        return {
            "success": bool(result.get("sent")),
            "condition_count": result.get("condition_count", 0),
            "stock_count": result.get("stock_count", 0),
            "message": "전송 완료" if result.get("sent") else "전송 실패 (로그 확인)",
        }
    except Exception as e:
        logger.error(f"텔레그램 즉시 전송 오류: {e}")
        raise HTTPException(status_code=500, detail="텔레그램 전송 중 오류가 발생했습니다.")


class TelegramPriceAlertRequest(BaseModel):
    stock_code: str
    target_price: int = Field(ge=1, le=2_000_000_000)


@router.get("/telegram/price-alerts")
async def get_telegram_price_alerts():
    from utils.telegram_price_alerts import list_price_alerts

    return {"items": list_price_alerts()}


@router.post("/telegram/price-alerts")
async def create_telegram_price_alert(request: TelegramPriceAlertRequest):
    from notifications.telegram_notifier import TelegramNotifier
    from utils.telegram_price_alerts import create_price_alert

    if not TelegramNotifier().is_configured():
        raise HTTPException(
            status_code=503,
            detail="텔레그램 설정이 없습니다. TELEGRAM_BOT_TOKEN/CHAT_ID를 확인하세요.",
        )
    try:
        return create_price_alert(request.stock_code, request.target_price)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.delete("/telegram/price-alerts/{alert_id}")
async def delete_telegram_price_alert(alert_id: int):
    from utils.telegram_price_alerts import delete_price_alert

    if not delete_price_alert(alert_id):
        raise HTTPException(status_code=404, detail="가격 알림을 찾을 수 없습니다.")
    return {"success": True}
