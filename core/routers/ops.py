import logging

from fastapi import APIRouter, HTTPException

from managers.ops_watchdog import ops_watchdog
from utils.ops_alert import ops_alert_dispatcher
from utils.ops_health import collect_ops_health

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("/ops/health")
async def get_ops_health():
    """운영 헬스 통합 — 엔진 하트비트·토큰·API 제한·잔고 정합·신호 적체·Ops 알림."""
    try:
        health = collect_ops_health()
        health["watchdog"] = ops_watchdog.get_status()
        health["recent_alerts"] = list(ops_alert_dispatcher.recent)[:5]
        return health
    except Exception as e:
        logger.error(f"Ops 헬스 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="Ops 헬스 조회 실패")


@router.get("/ops/alerts")
async def get_ops_alerts(limit: int = 30):
    """최근 Ops 알림 이력과 현재 추적 중인 이상 징후."""
    limit = min(max(limit, 1), 30)
    return {
        "recent": list(ops_alert_dispatcher.recent)[:limit],
        "tracking": ops_alert_dispatcher.active_state(),
        "watchdog": ops_watchdog.get_status(),
    }


@router.post("/ops/watchdog/run")
async def run_ops_watchdog_once():
    """워치독 평가 1회 즉시 실행 (장전 점검·수동 확인용)."""
    try:
        sent = await ops_watchdog.run_once()
        return {"sent": sent, "watchdog": ops_watchdog.get_status()}
    except Exception as e:
        logger.error(f"Ops 워치독 수동 실행 오류: {e}")
        raise HTTPException(status_code=500, detail="Ops 워치독 실행 실패")
