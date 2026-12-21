"""Ops 워치독 — 주기적으로 헬스를 평가해 이상 징후를 텔레그램/트레이로 알린다.

알림만 보내며 엔진 재기동은 하지 않는다(재기동은 기존 apply_auto_trade_state·장전 스크립트 몫).
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, List, Optional

from core.config import Config
from utils.ops_alert import deliver_alert, ops_alert_dispatcher
from utils.ops_health import collect_snapshot, evaluate_issues

logger = logging.getLogger(__name__)


class OpsWatchdog:
    def __init__(self) -> None:
        self.is_running = False
        self._task: Optional[asyncio.Task] = None
        self.last_run_at: Optional[str] = None
        self.last_error: Optional[str] = None

    @property
    def interval_sec(self) -> int:
        return max(30, int(Config.OPS_WATCHDOG_INTERVAL_SEC or 90))

    async def start_scheduler(self) -> None:
        if self.is_running:
            return
        self.is_running = True
        self._task = asyncio.create_task(self._loop())
        logger.info(f"🛠 [OPS] 워치독 시작 ({self.interval_sec}초 주기)")

    async def stop_scheduler(self) -> None:
        self.is_running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        logger.info("🛠 [OPS] 워치독 중지")

    async def run_once(self) -> List[Dict[str, Any]]:
        snapshot = collect_snapshot()
        issues = evaluate_issues(snapshot)
        sent = await asyncio.to_thread(ops_alert_dispatcher.process, issues, deliver_alert)
        from utils.datetime_kst import kst_now_iso

        self.last_run_at = kst_now_iso()
        self.last_error = None
        return sent

    async def _loop(self) -> None:
        # 서버 기동 직후 엔진이 첫 사이클을 돌 시간을 준다
        await asyncio.sleep(min(60, self.interval_sec))
        while self.is_running:
            try:
                await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.last_error = str(e)
                logger.warning(f"🛠 [OPS] 워치독 평가 실패: {e}")
            await asyncio.sleep(self.interval_sec)

    def get_status(self) -> Dict[str, Any]:
        return {
            "enabled": bool(Config.OPS_WATCHDOG_ENABLED),
            "running": bool(self.is_running and self._task and not self._task.done()),
            "interval_sec": self.interval_sec,
            "last_run_at": self.last_run_at,
            "last_error": self.last_error,
        }


ops_watchdog = OpsWatchdog()
