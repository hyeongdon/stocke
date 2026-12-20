"""앱 전역에서 공유하는 싱글톤과 자동매매 엔진 제어 함수.

`core.main`과 `core.routers.*`가 같은 인스턴스를 쓰도록 여기서 한 번만 생성한다.
"""
import asyncio
import logging
import os

from api.kiwoom_api import KiwoomAPI
from core.config import Config
from managers.auto_trade_scanner import auto_trade_scanner
from managers.buy_order_executor import buy_order_executor
from managers.condition_monitor import condition_monitor
from managers.stop_loss_manager import stop_loss_manager
from utils.auto_trade_activity_log import log_activity
from utils.auto_trade_engine import auto_trade_engines_allowed
from utils.naver_discussion_crawler import NaverStockDiscussionCrawler

logger = logging.getLogger(__name__)

config = Config()

static_dir = os.path.join(os.path.dirname(__file__), "..", "static")

# 키움 API 인스턴스
kiwoom_api = KiwoomAPI()

# 네이버 토론 크롤러 인스턴스
discussion_crawler = NaverStockDiscussionCrawler()

# 손절/익절 모니터링 매니저 — managers.stop_loss_manager 싱글톤 사용


def _schedule_stop_loss_monitoring():
    """포지션 동기화 루프 1개만 기동."""
    if stop_loss_manager.monitoring_task_running():
        return
    if stop_loss_manager.schedule_monitoring():
        task = asyncio.create_task(stop_loss_manager.start_monitoring())
        stop_loss_manager.attach_monitor_task(task)


async def apply_auto_trade_state(enabled: bool):
    """UI의 자동매매 ON/OFF에 따라 스캐너·매수 실행기를 제어한다.
    - ON  : 종목 스캐너 + 매수 실행기 + (미기동 시) 손절/동기화 루프
    - OFF : 스캐너·매수만 중지. 손절/동기화 루프는 유지(장마감 청산·kt00004 동기화).
    """
    try:
        if enabled:
            allowed, off_reason = auto_trade_engines_allowed()
            if not allowed:
                logger.info(
                    f"✅ [AUTO_TRADE] 자동매매 ON (DB) — {off_reason}, 스캐너·매수 미기동"
                )
                log_activity(
                    "SYSTEM",
                    f"자동매매 ON — {off_reason}, 스캐너·매수 대기",
                    "warn",
                )
                if not stop_loss_manager.monitoring_task_running():
                    _schedule_stop_loss_monitoring()
                return
            if not auto_trade_scanner.is_running:
                asyncio.create_task(auto_trade_scanner.start())
            if not buy_order_executor.is_running:
                asyncio.create_task(buy_order_executor.start_processing())
            if not stop_loss_manager.monitoring_task_running():
                _schedule_stop_loss_monitoring()
            logger.info("✅ [AUTO_TRADE] 자동매매 ON → 스캔/매수/동기화 시작")
            log_activity("SYSTEM", "자동매매 ON — 스캐너·매수·동기화 시작", "info")
        else:
            try:
                await auto_trade_scanner.stop()
            except Exception as e:
                logger.warning(f"[AUTO_TRADE] 스캐너 중지 경고: {e}")
            try:
                await buy_order_executor.stop_processing()
            except Exception as e:
                logger.warning(f"[AUTO_TRADE] 매수 실행기 중지 경고: {e}")
            # 장마감 청산·포지션 동기화는 자동매매 OFF와 무관하게 유지
            if not stop_loss_manager.monitoring_task_running():
                _schedule_stop_loss_monitoring()
            try:
                await condition_monitor.stop_all_monitoring()
            except Exception as e:
                logger.warning(f"[AUTO_TRADE] 조건 모니터링 중지 경고: {e}")
            logger.info("🛑 [AUTO_TRADE] 자동매매 OFF → 스캔·매수 중지 (동기화·장마감청산 루프 유지)")
            log_activity("SYSTEM", "자동매매 OFF — 스캔·매수 중지 (청산 루프 유지)", "warn")
    except Exception as e:
            logger.error(f"[AUTO_TRADE] 상태 적용 실패(enabled={enabled}): {e}")
