from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.sessions import SessionMiddleware
from contextlib import asynccontextmanager
import os
import asyncio
import time
from typing import Optional, Dict, Any, List, Tuple
import logging
from logging.handlers import RotatingFileHandler
from datetime import datetime, timezone
from urllib.parse import parse_qs, quote, urlsplit
import httpx
import re
import hmac

# 차트 생성 import
import pandas as pd
import numpy as np
import mplfinance as mpf
import matplotlib.pyplot as plt
import matplotlib.lines as mlines
import io
import base64
from ta.trend import IchimokuIndicator
from ta.momentum import RSIIndicator
from ta.volatility import BollingerBands
import warnings

# pandas와 ta 라이브러리의 FutureWarning 억제
warnings.filterwarnings('ignore', category=FutureWarning, module='ta')
warnings.filterwarnings('ignore', category=FutureWarning, module='pandas')

# DB 연동
from core.models import (
    get_db,
    AutoTradeCondition,
    AnalysisFavorite,
    AnalysisFavoriteFolder,
    AnalysisMemo,
    RecentPage,
    PendingBuySignal,
    AutoTradeSettings,
    WatchlistStock,
    TradingStrategy,
    StrategySignal,
    Position,
    PositionBuyFill,
    AccountBalanceSnapshot,
    ChartDrawing,
    get_auto_trade_settings_row,
)
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
from pydantic import BaseModel, Field
from managers.condition_monitor import condition_monitor
from api.kiwoom_api import KiwoomAPI, invalidate_account_balance_cache
from core.config import Config, get_account_mode
from utils.naver_discussion_crawler import NaverStockDiscussionCrawler

# 개선된 모듈들 import
from managers.signal_manager import signal_manager, SignalType, SignalStatus
from api.api_rate_limiter import api_rate_limiter
from managers.buy_order_executor import buy_order_executor
from managers.strategy_manager import strategy_manager
from managers.watchlist_sync_manager import watchlist_sync_manager
from managers.stop_loss_manager import NO_STOP_STRATEGIES, stop_loss_manager
from managers.auto_trade_scanner import auto_trade_scanner
from managers.scalping_strategy import scalping_manager
from managers.cleanup_scheduler import cleanup_scheduler
from managers.investor_flow_scheduler import investor_flow_scheduler
from managers.ma1592_universe_scheduler import ma1592_universe_scheduler
from managers.rwm_bowl_scheduler import rwm_bowl_scheduler
from managers.rsi_ladder_scheduler import rsi_ladder_scheduler
from managers.market_open_scheduler import market_open_scheduler, should_auto_start_now
from utils.debug_tracer import debug_tracer, enable_debug_mode, disable_debug_mode, is_debug_enabled
from utils.auto_trade_engine import (
    allows_new_buy,
    auto_trade_engines_allowed,
    check_daily_limits,
    get_today_realized_pnl,
    has_buy_conditions,
    in_trade_hours,
    new_buy_block_reason,
    should_resume_after_daily_limit_change,
)
from utils.market_hours import (
    in_linked_trading_session,
    is_krx_trading_day,
    is_stop_loss_monitoring_session,
    linked_trading_session_window_str,
    stop_loss_monitoring_window_str,
    trading_day_block_reason,
)
from utils.auto_trade_activity_log import activity_log, log_activity, merge_activity_events
from utils.datetime_kst import kst_today, kst_now_iso, utc_naive_to_api_iso
from utils.log_cleanup import cap_oversized_log
from utils.stock_news_progress import get_stock_news_progress
from utils.web_auth import (
    clear_login_failures,
    clear_session,
    is_public_path,
    login_locked_seconds,
    mark_session_login,
    record_login_failure,
    session_max_age_seconds,
    session_username,
    create_trusted_device_token,
    trusted_device_username,
    TRUSTED_DEVICE_COOKIE,
    TRUSTED_DEVICE_MAX_AGE_SECONDS,
    verify_credentials,
)
from utils.theme_map_store import (
    add_manual_stock_mapping,
    add_manual_stock_mappings_bulk,
    build_theme_source_cross_report,
    get_theme_batch_status,
    get_keywords_today,
    get_latest_map_by_codes as get_theme_map_by_codes,
    get_stocks_by_keyword,
    get_stocks_by_tag,
    get_tags_by_stock,
    get_theme_tags,
    get_theme_universe_coverage,
    list_articles_by_keyword,
    list_articles_by_stock,
    parse_manual_theme_mapping_file,
    parse_manual_theme_mapping_text,
    refresh_theme_mapping_snapshot,
)

config = Config()

# 로깅 설정
import sys

cap_oversized_log(config.LOG_FILE, config.LOG_MAX_BYTES)
_log_handlers: List[logging.Handler] = [
    RotatingFileHandler(
        config.LOG_FILE,
        maxBytes=max(1, config.LOG_MAX_BYTES),
        backupCount=max(1, config.LOG_BACKUP_COUNT),
        encoding='utf-8',
    ),
]
if config.LOG_CONSOLE:
    _log_handlers.append(logging.StreamHandler(sys.stdout))
else:
    # print() 등 직접 stdout 쓰기도 죽은 핸들에서 OSError 를 내므로 버린다
    sys.stdout = open(os.devnull, 'w', encoding='utf-8')
logging.basicConfig(
    level=getattr(logging, config.LOG_LEVEL),
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=_log_handlers,
)

# 콘솔 출력 인코딩 설정
if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8')
if hasattr(sys.stderr, 'reconfigure'):
    sys.stderr.reconfigure(encoding='utf-8')


class _SkipHealthCheckAccess(logging.Filter):
    """트레이·server.ps1 의 5초 주기 /docs 헬스체크는 접근 로그에서 뺀다."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        return not (isinstance(args, tuple) and len(args) >= 3 and args[2] == "/docs")


if not config.LOG_CONSOLE:
    from uvicorn.logging import AccessFormatter

    cap_oversized_log(config.ACCESS_LOG_FILE, 10 * 1024 * 1024)
    _access_handler = RotatingFileHandler(
        config.ACCESS_LOG_FILE,
        maxBytes=10 * 1024 * 1024,
        backupCount=3,
        encoding='utf-8',
    )
    _access_handler.setFormatter(AccessFormatter(
        '%(asctime)s - %(client_addr)s - "%(request_line)s" %(status_code)s',
        use_colors=False,
    ))
    _access_handler.addFilter(_SkipHealthCheckAccess())
    _uvicorn_access = logging.getLogger("uvicorn.access")
    _uvicorn_access.handlers = [_access_handler]
    _uvicorn_access.propagate = False

logger = logging.getLogger(__name__)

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


def _disable_windows_console_quickedit() -> None:
    """Windows 콘솔 QuickEdit 클릭 시 프로세스가 멈추는 현상 방지."""
    if os.name != "nt":
        return
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        enable_quick_edit = 0x0040
        enable_insert_mode = 0x0020
        for handle_id in (-10, -11, -12):
            handle = kernel32.GetStdHandle(handle_id)
            if handle in (0, -1):
                continue
            mode = ctypes.c_uint32()
            if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
                continue
            new_mode = mode.value & ~enable_quick_edit & ~enable_insert_mode
            kernel32.SetConsoleMode(handle, new_mode)
    except Exception:
        pass


_disable_windows_console_quickedit()


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup
    logger.info("🌐 [STARTUP] 애플리케이션 시작")

    # DB 테이블 자동 생성 (없으면 생성, 있으면 무시) - SQLite/PostgreSQL 공통
    try:
        from core.models import init_db
        init_db()
        logger.info("🗄️ [STARTUP] DB 테이블 초기화 완료")
        try:
            from utils.position_buy_fills import repair_positions_from_buy_fills
            for _db in get_db():
                repaired = repair_positions_from_buy_fills(_db)
                if repaired:
                    logger.info(f"🔧 [STARTUP] 체결 이력 기준 포지션 {repaired}건 보정")
                break
        except Exception as _e:
            logger.warning(f"🔧 [STARTUP] 포지션 체결 이력 보정 스킵: {_e}")
        try:
            from utils.position_sell_backfill import repair_missing_sell_orders
            for _db in get_db():
                sell_repaired = repair_missing_sell_orders(_db)
                if sell_repaired:
                    logger.info(f"🔧 [STARTUP] 누락 매도 체결 이력 {sell_repaired}건 보정")
                break
        except Exception as _e:
            logger.warning(f"🔧 [STARTUP] 매도 체결 이력 보정 스킵: {_e}")
    except Exception as e:
        logger.error(f"🗄️ [STARTUP] DB 초기화 실패: {e}")

    # 정적 파일 디렉토리 재확인
    static_dir = os.path.join(os.path.dirname(__file__), "..", "static")
    logger.info(f"🌐 [STARTUP] 정적 파일 디렉토리 재확인: {static_dir}")
    logger.info(f"🌐 [STARTUP] 디렉토리 존재: {os.path.exists(static_dir)}")
    if os.path.exists(static_dir):
        files = os.listdir(static_dir)
        logger.info(f"🌐 [STARTUP] 정적 파일 목록: {files}")
    
    # 키움 API 인증 및 연결
    # 기존 토큰 무효화 (투자구분이 바뀌었을 수 있음)
    kiwoom_api.token_manager.access_token = None
    kiwoom_api.token_manager.token_expiry = None
    
    if kiwoom_api.authenticate():
        logger.info("키움증권 API 인증 성공")

        async def _prewarm_account_balance():
            try:
                account_number = (
                    config.KIWOOM_MOCK_ACCOUNT_NUMBER
                    if config.KIWOOM_USE_MOCK_ACCOUNT
                    else config.KIWOOM_ACCOUNT_NUMBER
                )
                if account_number:
                    await asyncio.wait_for(
                        kiwoom_api.get_account_balance(account_number),
                        timeout=15.0,
                    )
                    logger.info("계좌 잔고 캐시 백그라운드 워밍 완료")
            except Exception as e:
                logger.warning(f"계좌 잔고 캐시 백그라운드 워밍 스킵: {e}")

        asyncio.create_task(_prewarm_account_balance())
        logger.info("계좌 잔고 캐시 백그라운드 워밍 시작")
        
        # WebSocket 연결 시도
        try:
            if await kiwoom_api.connect():
                logger.info("키움 API WebSocket 연결 성공")
                logger.info(f"키움 API 상태 - running: {kiwoom_api.running}, websocket: {kiwoom_api.websocket is not None}")
            else:
                logger.warning("키움 API WebSocket 연결 실패 - REST API만 사용")
        except Exception as e:
            logger.error(f"키움 API WebSocket 연결 중 오류: {e}")
            logger.warning("WebSocket 연결 실패 - REST API만 사용")
    else:
        logger.warning("키움 API 인증 실패 - 환경변수 확인 필요")
    
    logger.info("키움증권 조건식 모니터링 시스템 시작")
    
    # 자동매매 실행기: 장 시작 자동 기동 또는 DB is_enabled에 따라 시작
    try:
        settings_row = None
        for _db in get_db():
            settings_row = get_auto_trade_settings_row(_db)
            break

        if should_auto_start_now(settings_row):
            if settings_row and not settings_row.is_enabled:
                for _db in get_db():
                    _s = get_auto_trade_settings_row(_db)
                    if _s:
                        _s.is_enabled = True
                        _s.updated_at = datetime.utcnow()
                        _db.commit()
                    break
            await apply_auto_trade_state(True)
            market_open_scheduler.mark_started_today()
            log_activity("SYSTEM", "서버 시작 — 거래일 자동매매 기동", "info")
            logger.info("💰 [STARTUP] 거래일 자동매매 기동")
        elif settings_row and settings_row.is_enabled:
            # 매수창 밖이어도 apply — 스캐너/매수는 대기, 손절·동기화는 기동
            await apply_auto_trade_state(True)
            allowed, off = auto_trade_engines_allowed()
            if allowed:
                log_activity("SYSTEM", "서버 시작 — 자동매매 ON 상태로 기동", "info")
                logger.info("💰 [STARTUP] 자동매매 ON 상태 → 실행기 가동")
            else:
                log_activity("SYSTEM", f"서버 시작 — 자동매매 ON ({off}, 스캐너·매수 대기)", "warn")
                logger.info(f"💰 [STARTUP] 자동매매 ON — {off}, 스캐너·매수 미기동")
        else:
            logger.info("⏸️ [STARTUP] 자동매매 OFF 상태 → 실행기 미기동 (UI에서 시작)")

        # 손절/동기화: 매수창과 무관 — 08:00~19:30(NXT) 세션이면 기동
        if stop_loss_manager.monitoring_task_running():
            logger.info("🔄 [STARTUP] 포지션 동기화 루프 — 이미 기동됨 (중복 스킵)")
        elif is_stop_loss_monitoring_session(settings_row):
            _schedule_stop_loss_monitoring()
            logger.info(
                f"🔄 [STARTUP] 보유종목·손절 모니터 시작 "
                f"({stop_loss_manager.monitoring_interval}초 주기, {stop_loss_monitoring_window_str()})"
            )
            log_activity(
                "SYSTEM",
                f"손절 모니터 시작 ({stop_loss_monitoring_window_str()})",
                "info",
            )
        else:
            logger.info("🔄 [STARTUP] 손절 모니터 세션 외 — 포지션 동기화 루프 미기동")
            log_activity("SYSTEM", "손절 모니터 세션 외 — 동기화 루프 미기동", "warn")

        # 조건식 주기 검색은 기본 중지 (서버 재시작 시 이전 루프 잔존 방지)
        try:
            await condition_monitor.stop_all_monitoring()
        except Exception as e:
            logger.warning(f"[STARTUP] 조건식 모니터링 정리 경고: {e}")
    except Exception as e:
        logger.error(f"[STARTUP] 자동매매 상태 적용 실패: {e}")

    try:
        # 자정 정리 스케줄러 시작 (자동매매와 무관한 정리 작업)
        asyncio.create_task(cleanup_scheduler.start_scheduler())
        logger.info("🕛 [STARTUP] 자정 정리 스케줄러 시작")
    except Exception as e:
        logger.error(f"🕛 [STARTUP] 자정 정리 스케줄러 시작 실패: {e}")

    try:
        asyncio.create_task(market_open_scheduler.start_scheduler())
        logger.info("🕗 [STARTUP] 장 시작 자동매매 스케줄러 시작")
    except Exception as e:
        logger.error(f"🕗 [STARTUP] 장 시작 자동매매 스케줄러 시작 실패: {e}")

    try:
        asyncio.create_task(investor_flow_scheduler.start_scheduler())
        logger.info("📊 [STARTUP] 수급·지수 스냅샷 스케줄러 시작")
    except Exception as e:
        logger.error(f"📊 [STARTUP] 수급·지수 스냅샷 스케줄러 시작 실패: {e}")

    try:
        from utils.market_indices import refresh_market_indices_if_due

        # 디스크/메모리 캐시 워밍 — 대시보드 첫 /market/indices 가 네이버를 기다리지 않게
        asyncio.create_task(asyncio.to_thread(refresh_market_indices_if_due, True))
        logger.info("📊 [STARTUP] 시장지수 캐시 백그라운드 워밍")
    except Exception as e:
        logger.warning(f"📊 [STARTUP] 시장지수 캐시 워밍 스킵: {e}")

    try:
        asyncio.create_task(ma1592_universe_scheduler.start_scheduler())
        logger.info("📈 [STARTUP] MA1592 장부 정리 스케줄러 시작")
    except Exception as e:
        logger.error(f"📈 [STARTUP] MA1592 장부 정리 스케줄러 시작 실패: {e}")

    try:
        asyncio.create_task(rwm_bowl_scheduler.start_scheduler())
        logger.info("🥣 [STARTUP] RWM 밥그릇 스케줄러 시작")
    except Exception as e:
        logger.error(f"🥣 [STARTUP] RWM 밥그릇 스케줄러 시작 실패: {e}")

    try:
        asyncio.create_task(rsi_ladder_scheduler.start_scheduler())
    except Exception as e:
        logger.error(f"🪜 [STARTUP] 매수사다리 스케줄러 시작 실패: {e}")

    condition_alert_scheduler = None
    condition_alert_task = None
    try:
        from utils.condition_alert_scheduler import ConditionAlertScheduler

        condition_alert_scheduler = ConditionAlertScheduler(kiwoom_api)
        app.state.condition_alert_scheduler = condition_alert_scheduler
        condition_alert_task = asyncio.create_task(condition_alert_scheduler.run())
    except Exception as e:
        logger.exception("🔔 [STARTUP] 조건식 알림 스케줄러 시작 실패: %s", e)

    condition_realtime_task = None
    try:
        from notifications.condition_realtime_alert import MainSocketConditionAlerter

        condition_realtime_task = asyncio.create_task(
            MainSocketConditionAlerter(kiwoom_api).run_forever()
        )
    except Exception as e:
        logger.exception("🔔 [STARTUP] 실시간 편입 알림 시작 실패: %s", e)

    price_alert_scheduler = None
    price_alert_task = None
    try:
        from utils.telegram_price_alerts import TelegramPriceAlertScheduler

        price_alert_scheduler = TelegramPriceAlertScheduler(kiwoom_api)
        app.state.telegram_price_alert_scheduler = price_alert_scheduler
        price_alert_task = asyncio.create_task(price_alert_scheduler.run())
    except Exception as e:
        logger.exception("🔔 [STARTUP] 텔레그램 가격 알림 스케줄러 시작 실패: %s", e)
    
    yield
    
    # Shutdown
    logger.info("모니터링 시스템 종료")
    if condition_alert_scheduler:
        condition_alert_scheduler.stop()
    if condition_alert_task:
        try:
            await condition_alert_task
        except Exception as e:
            logger.error("🔔 [SHUTDOWN] 조건식 알림 스케줄러 종료 실패: %s", e)
    if condition_realtime_task:
        condition_realtime_task.cancel()
        try:
            await condition_realtime_task
        except asyncio.CancelledError:
            pass
    if price_alert_scheduler:
        price_alert_scheduler.stop()
    if price_alert_task:
        try:
            await price_alert_task
        except Exception as e:
            logger.error("🔔 [SHUTDOWN] 텔레그램 가격 알림 스케줄러 종료 실패: %s", e)
    
    # 개선된 시스템들 종료
    try:
        await auto_trade_scanner.stop()
        logger.info("📈 [SHUTDOWN] 자동매매 스캐너 종료")
    except Exception as e:
        logger.error(f"📈 [SHUTDOWN] 자동매매 스캐너 종료 실패: {e}")

    try:
        await buy_order_executor.stop_processing()
        logger.info("💰 [SHUTDOWN] 매수 주문 실행기 종료")
    except Exception as e:
        logger.error(f"💰 [SHUTDOWN] 매수 주문 실행기 종료 실패: {e}")
    
    try:
        await stop_loss_manager.stop_monitoring()
        logger.info("🛡️ [SHUTDOWN] 손절/익절 모니터링 종료")
    except Exception as e:
        logger.error(f"🛡️ [SHUTDOWN] 손절/익절 모니터링 종료 실패: {e}")

    try:
        await investor_flow_scheduler.stop_scheduler()
        logger.info("📊 [SHUTDOWN] 수급 스냅샷 스케줄러 종료")
    except Exception as e:
        logger.error(f"📊 [SHUTDOWN] 수급 스냅샷 스케줄러 종료 실패: {e}")

    try:
        await ma1592_universe_scheduler.stop_scheduler()
        logger.info("📈 [SHUTDOWN] MA1592 장부 정리 스케줄러 종료")
    except Exception as e:
        logger.error(f"📈 [SHUTDOWN] MA1592 장부 정리 스케줄러 종료 실패: {e}")

    try:
        await rwm_bowl_scheduler.stop_scheduler()
    except Exception as e:
        logger.error(f"🥣 [SHUTDOWN] RWM 밥그릇 스케줄러 종료 실패: {e}")

    try:
        await rsi_ladder_scheduler.stop_scheduler()
    except Exception as e:
        logger.error(f"🪜 [SHUTDOWN] 매수사다리 스케줄러 종료 실패: {e}")
    
    await condition_monitor.stop_all_monitoring()
    # WebSocket 우아한 종료
    await kiwoom_api.graceful_shutdown()
    logger.info("키움 API WebSocket 연결 종료 완료")

app = FastAPI(
    title="키움증권 조건식 모니터링 시스템",
    description="사용자가 지정한 조건식을 통해 종목을 실시간으로 감시하는 시스템",
    version="1.0.0",
    lifespan=lifespan
)

@app.middleware("http")
async def prevent_html_page_caching(request: Request, call_next):
    response = await call_next(request)
    content_type = response.headers.get("content-type", "")
    if request.method in {"GET", "HEAD"} and (
        request.url.path.endswith(".html") or content_type.startswith("text/html")
    ):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    elif request.method in {"GET", "HEAD"} and request.url.path.startswith("/static/") and (
        request.url.path.endswith((".js", ".css", ".json"))
    ):
        response.headers["Cache-Control"] = "no-cache"
    return response

# 정적 파일 서빙 설정
static_dir = os.path.join(os.path.dirname(__file__), "..", "static")
logger.info(f"🌐 [STATIC] 정적 파일 디렉토리: {static_dir}")
logger.info(f"🌐 [STATIC] 디렉토리 존재 여부: {os.path.exists(static_dir)}")
if os.path.exists(static_dir):
    app.mount("/static", StaticFiles(directory=static_dir), name="static")
    logger.info("🌐 [STATIC] 정적 파일 마운트 완료")
else:
    logger.error("🌐 [STATIC] 정적 파일 디렉토리를 찾을 수 없습니다!")

# CORS 설정
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


class WebAuthMiddleware(BaseHTTPMiddleware):
    """세션 미로그인 시 HTML은 /login, API는 401."""

    async def dispatch(self, request: Request, call_next):
        if not Config.AUTH_ENABLED:
            return await call_next(request)
        path = request.url.path
        authenticated = bool(session_username(request.session))
        if not authenticated:
            trusted_username = trusted_device_username(
                request.cookies.get(TRUSTED_DEVICE_COOKIE)
            )
            if trusted_username:
                mark_session_login(request.session, trusted_username)
                authenticated = True
        if authenticated:
            if request.method in ("GET", "HEAD") and path in {"/login", "/static/login.html"}:
                return RedirectResponse(url="/", status_code=302)
            return await call_next(request)
        if is_public_path(path):
            return await call_next(request)

        accept = (request.headers.get("accept") or "").lower()
        wants_html = (
            request.method in ("GET", "HEAD")
            and (
                "text/html" in accept
                or path.endswith(".html")
                or path in {
                    "/dashboard",
                    "/glossary",
                    "/analysis",
                    "/theme-map",
                    "/indicators",
                    "/chart-orderbook",
                    "/verify",
                    "/exit-replay",
                    "/api-explorer",
                    "/status",
                    "/ladder",
                    "/sell-ladder",
                }
            )
        )
        if wants_html:
            next_path = path if path.startswith("/") else "/dashboard"
            qs = request.url.query
            if qs:
                next_path = f"{next_path}?{qs}"
            return RedirectResponse(
                url=f"/login?next={quote(next_path, safe='/?&=')}",
                status_code=302,
            )
        return JSONResponse({"detail": "로그인이 필요합니다."}, status_code=401)


# 나중에 추가한 미들웨어가 바깥에서 먼저 실행 → Session이 Auth보다 먼저 동작
app.add_middleware(WebAuthMiddleware)
app.add_middleware(
    SessionMiddleware,
    secret_key=Config.AUTH_SESSION_SECRET,
    session_cookie="stocke_session",
    max_age=session_max_age_seconds(),
    same_site="lax",
    https_only=False,
)

# 키움 API 인스턴스
kiwoom_api = KiwoomAPI()

# 네이버 토론 크롤러 인스턴스
discussion_crawler = NaverStockDiscussionCrawler()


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

class TradingSettingsRequest(BaseModel):
    is_enabled: bool
    max_invest_amount: int
    stop_loss_rate: float
    take_profit_rate: float
    # 고급 설정 (모두 선택적 — 미전달 시 기존값 유지)
    watchlist_codes: Optional[str] = None
    screener_condition_names: Optional[str] = None
    screener_verify_condition_names: Optional[str] = None
    use_sangtta: Optional[bool] = None
    sangtta_condition_names: Optional[str] = None
    sangtta_verify_condition_names: Optional[str] = None
    sangtta_max_slots: Optional[int] = None
    sangtta_buy_amount: Optional[int] = None
    sangtta_buy_deposit_pct: Optional[float] = None
    sangtta_trade_start_time: Optional[str] = None
    sangtta_trade_end_time: Optional[str] = None
    sangtta_change_min: Optional[float] = None
    sangtta_change_max: Optional[float] = None
    limit_break_soft_pct: Optional[float] = None
    limit_break_hard_pct: Optional[float] = None
    sharp_drop_soft_pct: Optional[float] = None
    sharp_drop_hard_pct: Optional[float] = None
    soft_confirm_polls: Optional[int] = None
    use_breakout: Optional[bool] = None
    breakout_condition_names: Optional[str] = None
    breakout_verify_condition_names: Optional[str] = None
    breakout_max_slots: Optional[int] = None
    breakout_buy_amount: Optional[int] = None
    breakout_buy_deposit_pct: Optional[float] = None
    breakout_trade_start_time: Optional[str] = None
    breakout_trade_end_time: Optional[str] = None
    breakout_level_mode: Optional[str] = None
    breakout_n_day: Optional[int] = None
    breakout_vol_mult: Optional[float] = None
    breakout_body_pct: Optional[float] = None
    breakout_range_mult: Optional[float] = None
    breakout_require_ma20_cross: Optional[bool] = None  # MA20 필터 ON/OFF
    breakout_ma20_mode: Optional[str] = None  # above|cross
    # 돌파봉 포함 N봉(5분). 3=돌파+후속2, 1=유예없음. 대기=보류(FAILED 아님)
    breakout_ma20_grace_bars: Optional[int] = None
    breakout_max_change_pct: Optional[float] = None
    breakout_stop_loss_pct: Optional[float] = None
    breakout_trailing_start_pct: Optional[float] = None
    breakout_trailing_pct: Optional[float] = None
    struct_break_soft_pct: Optional[float] = None
    struct_break_hard_pct: Optional[float] = None
    breakout_entry_hard: Optional[bool] = None
    breakout_entry_soft: Optional[bool] = None
    breakout_entry_soft_polls: Optional[int] = None
    breakout_entry_hold: Optional[bool] = None
    breakout_hold_expire_bars: Optional[int] = None
    breakout_hold_rsi_min: Optional[float] = None
    breakout_rsi_period: Optional[int] = None
    # 5분 게이트 통과 종목만 ka90008. True=최근 N칸 중 M칸 이상 프로그램 순매수
    breakout_require_program_net: Optional[bool] = None
    breakout_program_lookback: Optional[int] = None  # N칸(1분), 기본 5
    breakout_program_min_buy: Optional[int] = None  # M칸 순매수, 기본 3
    use_jongga: Optional[bool] = None
    jongga_max_slots: Optional[int] = None
    jongga_buy_amount: Optional[int] = None
    jongga_buy_deposit_pct: Optional[float] = None
    jongga_trade_start_time: Optional[str] = None
    jongga_pick_end_time: Optional[str] = None
    jongga_trade_end_time: Optional[str] = None
    jongga_rank_limit: Optional[int] = None
    jongga_stop_loss_pct: Optional[float] = None
    jongga_trailing_start_pct: Optional[float] = None
    jongga_trailing_pct: Optional[float] = None
    jongga_w_pullback: Optional[float] = None
    jongga_w_amount: Optional[float] = None
    jongga_w_change: Optional[float] = None
    jongga_pig_split: Optional[bool] = None
    jongga_leg1_pct: Optional[float] = None
    jongga_leg2_pct: Optional[float] = None
    jongga_leg3_pct: Optional[float] = None
    jongga_leg2_start_time: Optional[str] = None
    jongga_leg3_start_time: Optional[str] = None
    jongga_leg3_end_time: Optional[str] = None
    jongga_avg_down_pct: Optional[float] = None
    jongga_pig_bid_ask_ratio: Optional[float] = None
    jongga_pig_levels: Optional[int] = None
    use_fractal: Optional[bool] = None
    fractal_condition_names: Optional[str] = None
    fractal_verify_condition_names: Optional[str] = None
    fractal_max_slots: Optional[int] = None
    fractal_watch_slots: Optional[int] = None
    fractal_trade_start_time: Optional[str] = None
    fractal_trade_end_time: Optional[str] = None
    fractal_risk_pct: Optional[float] = None
    fractal_qty_cap: Optional[int] = None
    fractal_rr: Optional[float] = None
    fractal_stop_ema: Optional[int] = None
    fractal_stop_tick_buffer: Optional[int] = None
    fractal_watching_timeout_min: Optional[int] = None
    fractal_liquidate_before_close: Optional[bool] = None
    fractal_liquidate_time: Optional[str] = None
    fractal_invalidation_100ema: Optional[bool] = None
    use_ma1592: Optional[bool] = None
    ma1592_condition_names: Optional[str] = None
    ma1592_max_slots: Optional[int] = None
    ma1592_l1_limit: Optional[int] = None
    ma1592_ma_source: Optional[str] = None
    ma1592_require_ma_slope_up: Optional[bool] = None
    ma1592_min_trading_value: Optional[int] = None
    ma1592_hold_bars: Optional[int] = None
    ma1592_break_before_entry_pct: Optional[float] = None
    ma1592_touch_buffer_pct: Optional[float] = None
    ma1592_require_bullish_candle: Optional[bool] = None
    ma1592_prev_high_lookback_days: Optional[int] = None
    ma1592_tp1_frac: Optional[float] = None
    ma1592_take_profit_pct: Optional[float] = None
    ma1592_stop_pct: Optional[float] = None
    ma1592_hard_break_pct: Optional[float] = None
    ma1592_large_break_pct: Optional[float] = None
    ma1592_trail_pct: Optional[float] = None
    ma1592_impulse_min_pct: Optional[float] = None
    ma1592_crash_pct: Optional[float] = None
    ma1592_crash_bars: Optional[int] = None
    ma1592_setup_expire_days: Optional[int] = None
    ma1592_max_hold_days: Optional[int] = None
    ma1592_flatten_eod: Optional[bool] = None
    ma1592_risk_per_trade_pct: Optional[float] = None
    ma1592_max_invest_amount: Optional[int] = None
    ma1592_trade_start_time: Optional[str] = None
    ma1592_trade_end_time: Optional[str] = None
    ma1592_hold_mode: Optional[str] = None
    ma1592_exec_tf: Optional[str] = None
    ma1592_entry_trigger: Optional[str] = None
    ma1592_price_lead_near_pct: Optional[float] = None
    ma1592_price_lead_far_pct: Optional[float] = None
    ma1592_ledger_purge_tf: Optional[str] = None
    ma1592_leg1_pct: Optional[float] = None
    ma1592_leg2_pct: Optional[float] = None
    ma1592_leg3_pct: Optional[float] = None
    ma1592_scale_gap_pct: Optional[float] = None
    ma1592_scale_hold_bars: Optional[int] = None
    market_risk_block_ma1592: Optional[bool] = None
    market_surge_block_ma1592: Optional[bool] = None
    use_rwm_bowl: Optional[bool] = None
    rwm_condition_names: Optional[str] = None
    rwm_manual_codes: Optional[str] = None
    rwm_max_slots: Optional[int] = None
    rwm_max_new_per_day: Optional[int] = None
    rwm_risk_per_trade_pct: Optional[float] = None
    rwm_max_position_pct: Optional[float] = None
    rwm_max_invest_amount: Optional[int] = None
    rwm_rsi_os_weekly: Optional[float] = None
    rwm_rsi_os_daily: Optional[float] = None
    rwm_rsi_pair_days: Optional[int] = None
    rwm_bowl_lookback: Optional[int] = None
    rwm_gc_fresh_days: Optional[int] = None
    rwm_near_gap_pct: Optional[float] = None
    rwm_ma60_slope_min_pct: Optional[float] = None
    rwm_m_fresh_days: Optional[int] = None
    rwm_pb_start: Optional[str] = None
    rwm_pb_end: Optional[str] = None
    rwm_max_entry_above_pct: Optional[float] = None
    rwm_intraday_hard_buf_pct: Optional[float] = None
    rwm_max_hold_days: Optional[int] = None
    rwm_manual_daily_report: Optional[bool] = None
    rwm_params: Optional[str] = None
    market_risk_block_rwm_bowl: Optional[bool] = None
    market_surge_block_rwm_bowl: Optional[bool] = None
    include_leverage: Optional[bool] = None
    include_inverse: Optional[bool] = None
    include_double_inverse: Optional[bool] = None
    buy_below_price: Optional[int] = None
    min_change_rate_buy: Optional[float] = None
    trailing_stop_pct: Optional[float] = None
    atr_mult_stop: Optional[float] = None
    atr_mult_trail: Optional[float] = None
    atr_period: Optional[int] = None
    profit_lock_trigger: Optional[float] = None
    profit_lock_floor: Optional[float] = None
    use_entry_gate: Optional[bool] = None
    require_above_open: Optional[bool] = None
    require_above_vwap: Optional[bool] = None
    day_position_min: Optional[float] = None
    day_position_max: Optional[float] = None
    volume_ratio_min: Optional[float] = None
    legacy_rsi_min: Optional[float] = None
    legacy_rsi_max: Optional[float] = None
    legacy_max_slots: Optional[int] = None
    use_legacy: Optional[bool] = None
    legacy_ema_exit_enabled: Optional[bool] = None
    legacy_ema_exit_period: Optional[int] = None
    legacy_ema_exit_soft_min: Optional[int] = None
    legacy_ema_exit_band_pct: Optional[float] = None
    sizing_method: Optional[str] = None
    buy_amount_unit: Optional[str] = None
    initial_min_amount: Optional[int] = None
    initial_max_amount: Optional[int] = None
    initial_min_deposit_pct: Optional[float] = None
    initial_max_deposit_pct: Optional[float] = None
    signal_min_threshold: Optional[float] = None
    signal_max_threshold: Optional[float] = None
    add_buy_amount: Optional[int] = None
    add_buy_deposit_pct: Optional[float] = None
    add_buy_trigger: Optional[float] = None
    manual_avg_down_pct: Optional[float] = None
    max_concurrent_positions: Optional[int] = None
    cash_reserve_pct: Optional[float] = None
    max_daily_buys: Optional[int] = None
    daily_loss_limit: Optional[int] = None
    daily_profit_target: Optional[int] = None
    market_risk_enabled: Optional[bool] = None
    market_risk_index: Optional[str] = None
    market_risk_change_pct: Optional[float] = None
    market_risk_max_buys_per_strategy: Optional[int] = None
    market_risk_block_legacy: Optional[bool] = None
    market_risk_block_sangtta: Optional[bool] = None
    market_risk_block_breakout: Optional[bool] = None
    market_risk_block_jongga: Optional[bool] = None
    market_risk_block_fractal: Optional[bool] = None
    market_surge_enabled: Optional[bool] = None
    market_surge_index: Optional[str] = None
    market_surge_change_pct: Optional[float] = None
    market_surge_max_buys_per_strategy: Optional[int] = None
    market_surge_block_legacy: Optional[bool] = None
    market_surge_block_sangtta: Optional[bool] = None
    market_surge_block_breakout: Optional[bool] = None
    market_surge_block_jongga: Optional[bool] = None
    market_surge_block_fractal: Optional[bool] = None
    crash_sync_block_enabled: Optional[bool] = None
    crash_sync_index_pct: Optional[float] = None
    crash_sync_error_pct: Optional[float] = None
    crash_sync_pullback_cap_pct: Optional[float] = None
    reorder_cooldown_sec: Optional[int] = None
    trade_start_time: Optional[str] = None
    trade_end_time: Optional[str] = None
    scan_interval_sec: Optional[int] = None
    liquidate_before_close: Optional[bool] = None
    liquidate_time: Optional[str] = None
    overnight_keep_slots: Optional[int] = None
    overnight_max_per_strategy: Optional[int] = None
    order_method: Optional[str] = None

# 자동매매 설정에서 프론트와 주고받는 전체 필드 목록
AUTO_TRADE_FIELDS = [
    "is_enabled", "max_invest_amount", "stop_loss_rate", "take_profit_rate",
    "watchlist_codes", "screener_condition_names", "screener_verify_condition_names",
    "use_sangtta", "sangtta_condition_names", "sangtta_verify_condition_names",
    "use_breakout", "breakout_condition_names", "breakout_verify_condition_names",
    "use_jongga",
    "include_leverage", "include_inverse", "include_double_inverse",
    "buy_below_price", "min_change_rate_buy",
    "trailing_stop_pct", "atr_mult_stop", "atr_mult_trail", "atr_period",
    "profit_lock_trigger", "profit_lock_floor",
    "use_entry_gate", "require_above_open", "require_above_vwap",
    "day_position_min", "day_position_max", "volume_ratio_min",
    "legacy_rsi_min", "legacy_rsi_max", "legacy_max_slots", "use_legacy",
    "legacy_ema_exit_enabled", "legacy_ema_exit_period", "legacy_ema_exit_soft_min",
    "legacy_ema_exit_band_pct",
    "sizing_method", "buy_amount_unit",
    "initial_min_amount", "initial_max_amount",
    "initial_min_deposit_pct", "initial_max_deposit_pct",
    "signal_min_threshold", "signal_max_threshold",
    "add_buy_amount", "add_buy_deposit_pct", "add_buy_trigger", "manual_avg_down_pct",
    "max_concurrent_positions", "cash_reserve_pct", "max_daily_buys", "daily_loss_limit", "daily_profit_target",
    "market_risk_enabled", "market_risk_index", "market_risk_change_pct",
    "market_risk_max_buys_per_strategy",
    "market_risk_block_legacy", "market_risk_block_sangtta", "market_risk_block_breakout",
    "market_risk_block_jongga", "market_risk_block_fractal", "market_risk_block_ma1592",
    "market_surge_enabled", "market_surge_index", "market_surge_change_pct",
    "market_surge_max_buys_per_strategy",
    "market_surge_block_legacy", "market_surge_block_sangtta", "market_surge_block_breakout",
    "market_surge_block_jongga", "market_surge_block_fractal", "market_surge_block_ma1592",
    "crash_sync_block_enabled", "crash_sync_index_pct", "crash_sync_error_pct",
    "crash_sync_pullback_cap_pct",
    "reorder_cooldown_sec", "trade_start_time", "trade_end_time", "scan_interval_sec",
    "liquidate_before_close", "liquidate_time", "overnight_keep_slots", "overnight_max_per_strategy", "order_method",
    # 상따 전용 설정
    "sangtta_max_slots", "sangtta_buy_amount", "sangtta_buy_deposit_pct",
    "sangtta_trade_start_time", "sangtta_trade_end_time",
    "sangtta_change_min", "sangtta_change_max",
    "limit_break_soft_pct", "limit_break_hard_pct",
    "sharp_drop_soft_pct", "sharp_drop_hard_pct", "soft_confirm_polls",
    # 과매도 돌파 전용 설정
    "breakout_max_slots", "breakout_buy_amount", "breakout_buy_deposit_pct",
    "breakout_trade_start_time", "breakout_trade_end_time",
    "breakout_level_mode", "breakout_n_day", "breakout_vol_mult",
    "breakout_body_pct", "breakout_range_mult", "breakout_require_ma20_cross",
    "breakout_ma20_mode", "breakout_ma20_grace_bars",
    "breakout_max_change_pct", "breakout_stop_loss_pct",
    "breakout_trailing_start_pct", "breakout_trailing_pct",
    "struct_break_soft_pct", "struct_break_hard_pct",
    "breakout_entry_hard", "breakout_entry_soft", "breakout_entry_soft_polls",
    "breakout_entry_hold", "breakout_hold_expire_bars",
    "breakout_hold_rsi_min", "breakout_rsi_period",
    "breakout_require_program_net", "breakout_program_lookback",
    "breakout_program_min_buy",
    # 종가배팅 전용 설정
    "use_jongga", "jongga_max_slots", "jongga_buy_amount", "jongga_buy_deposit_pct",
    "jongga_trade_start_time", "jongga_pick_end_time", "jongga_trade_end_time",
    "jongga_rank_limit", "jongga_stop_loss_pct",
    "jongga_trailing_start_pct", "jongga_trailing_pct",
    "jongga_w_pullback", "jongga_w_amount", "jongga_w_change",
    "jongga_pig_split", "jongga_leg1_pct", "jongga_leg2_pct", "jongga_leg3_pct",
    "jongga_leg2_start_time", "jongga_leg3_start_time", "jongga_leg3_end_time",
    "jongga_avg_down_pct", "jongga_pig_bid_ask_ratio", "jongga_pig_levels",
    "use_fractal", "fractal_condition_names", "fractal_verify_condition_names",
    "fractal_max_slots", "fractal_watch_slots",
    "fractal_trade_start_time", "fractal_trade_end_time",
    "fractal_risk_pct", "fractal_qty_cap", "fractal_rr",
    "fractal_stop_ema", "fractal_stop_tick_buffer",
    "fractal_watching_timeout_min",
    "fractal_liquidate_before_close", "fractal_liquidate_time",
    "fractal_invalidation_100ema",
    "use_ma1592", "ma1592_condition_names", "ma1592_max_slots", "ma1592_l1_limit", "ma1592_ma_source",
    "ma1592_require_ma_slope_up", "ma1592_min_trading_value", "ma1592_hold_bars",
    "ma1592_break_before_entry_pct", "ma1592_touch_buffer_pct",
    "ma1592_require_bullish_candle", "ma1592_prev_high_lookback_days",
    "ma1592_tp1_frac", "ma1592_take_profit_pct", "ma1592_stop_pct",
    "ma1592_hard_break_pct", "ma1592_large_break_pct", "ma1592_trail_pct",
    "ma1592_impulse_min_pct",
    "ma1592_crash_pct", "ma1592_crash_bars", "ma1592_setup_expire_days",
    "ma1592_max_hold_days", "ma1592_flatten_eod", "ma1592_risk_per_trade_pct",
    "ma1592_max_invest_amount", "ma1592_trade_start_time", "ma1592_trade_end_time",
    "ma1592_hold_mode", "ma1592_exec_tf", "ma1592_entry_trigger",
    "ma1592_price_lead_near_pct", "ma1592_price_lead_far_pct", "ma1592_ledger_purge_tf",
    "ma1592_leg1_pct", "ma1592_leg2_pct", "ma1592_leg3_pct",
    "ma1592_scale_gap_pct", "ma1592_scale_hold_bars",
    "use_rwm_bowl", "rwm_condition_names", "rwm_manual_codes",
    "rwm_max_slots", "rwm_max_new_per_day", "rwm_risk_per_trade_pct",
    "rwm_max_position_pct", "rwm_max_invest_amount",
    "rwm_rsi_os_weekly", "rwm_rsi_os_daily", "rwm_rsi_pair_days", "rwm_bowl_lookback",
    "rwm_gc_fresh_days", "rwm_near_gap_pct", "rwm_ma60_slope_min_pct", "rwm_m_fresh_days",
    "rwm_pb_start", "rwm_pb_end", "rwm_max_entry_above_pct",
    "rwm_intraday_hard_buf_pct", "rwm_max_hold_days", "rwm_manual_daily_report",
    "rwm_params", "market_risk_block_rwm_bowl", "market_surge_block_rwm_bowl",
]


def _balance_int(v) -> int:
    from api.kiwoom_api import _parse_kiwoom_int
    return _parse_kiwoom_int(v)


def _active_holdings(holdings) -> list:
    """수량>0인 보유 종목만."""
    out = []
    for h in holdings or []:
        if not isinstance(h, dict):
            continue
        qty = _balance_int(h.get("qty") or h.get("rmnd_qty"))
        if qty > 0:
            out.append(h)
    return out


def resolve_balance_stock_eval(stock_eval_api: int, holdings) -> tuple:
    """주식 평가합 — 보유 종목 합산 우선. 보유 0이면 API tot_est_amt 무시.

    Returns: (stock_eval, stock_eval_sum, holding_count, stale_api_stock_eval)
    """
    active = _active_holdings(holdings)
    stock_eval_sum = sum(_balance_int(h.get("evlt_amt")) for h in active)
    count = len(active)
    if count == 0:
        stale = stock_eval_api if stock_eval_api > 0 else 0
        return 0, 0, 0, stale
    if stock_eval_sum > 0:
        return stock_eval_sum, stock_eval_sum, count, 0
    if stock_eval_api > 0:
        return stock_eval_api, stock_eval_sum, count, 0
    return 0, stock_eval_sum, count, 0


def enrich_balance_cash_reserve(balance_data: dict) -> dict:
    """계좌 잔고 응답에 현금 보유·매수 가능·자금 내역 분해 필드를 추가."""
    from utils.auto_trade_engine import compute_investable_cash, cash_reserve_pct

    entr = _balance_int(balance_data.get("entr"))
    d2 = _balance_int(balance_data.get("d2_entra"))
    stock_eval_api = _balance_int(balance_data.get("tot_est_amt"))
    aset_evlt = _balance_int(balance_data.get("aset_evlt_amt"))
    total_asset = _balance_int(balance_data.get("prsm_dpst_aset_amt"))
    if total_asset <= 0:
        total_asset = aset_evlt

    holdings = balance_data.get("stk_acnt_evlt_prst") or []
    stock_eval, stock_eval_sum, holding_count, stale_api_stock = resolve_balance_stock_eval(
        stock_eval_api, holdings,
    )

    settings = None
    cash_snapshot = None
    holding_invested = 0  # HOLDING 포지션 투자금 합산 (entr T+2 지연 보정용)
    for db in get_db():
        settings = get_auto_trade_settings_row(db)
        snap = (
            db.query(AccountBalanceSnapshot)
            .order_by(AccountBalanceSnapshot.as_of_date.desc())
            .first()
        )
        if snap:
            cash_snapshot = {
                "date": snap.as_of_date.isoformat(),
                "deposit_d0": int(snap.deposit_d0 or 0),
                "deposit_d2": int(snap.deposit_d2 or 0),
                "settlement_gap": int(snap.settlement_gap or 0),
                "synced_at": snap.synced_at.isoformat() if snap.synced_at else None,
            }
        # 키움 entr(주문가능금액)은 당일 체결을 T+2 기준으로 지연 반영하므로
        # 현재 HOLDING 중인 포지션의 실제 투자금을 차감하여 investable_cash를 보정한다
        holding_rows = db.query(Position.actual_buy_amount).filter(
            Position.status == "HOLDING"
        ).all()
        holding_invested = sum(r[0] or 0 for r in holding_rows)
        break
    # entr에서 이미 투자된 금액을 차감한 실질 주문가능금액
    entr_adjusted = max(0, entr - holding_invested)
    if holding_invested > 0:
        logger.info(
            f"💰 [BALANCE] entr 보정: {entr:,}원 - HOLDING투자금 {holding_invested:,}원"
            f" = 실질가용 {entr_adjusted:,}원"
        )
    pct = cash_reserve_pct(settings) if settings else 10.0
    investable_raw, reserve = compute_investable_cash(entr_adjusted, settings)
    investable = investable_raw
    d2_cap_applied = False
    if d2 <= 0:
        investable = 0
    elif investable_raw > d2:
        investable = d2
        d2_cap_applied = True

    # T+2 정산 지연 보정: entr에 당일 매수대금이 미반영된 경우 이중 계산 방지.
    # holding_invested만큼 차감된 entr_adjusted를 사용하면
    # computed_total ≈ prsm_dpst_aset_amt (total_asset) 에 수렴한다.
    computed_total = entr_adjusted + stock_eval
    total_gap = total_asset - computed_total if total_asset > 0 else 0
    if holding_count == 0:
        effective_total = entr
        total_stale = total_asset > entr + 1
    else:
        effective_total = total_asset if total_asset > 0 else computed_total
        total_stale = total_asset > 0 and abs(total_gap) > 1

    balance_data["cash_reserve_pct"] = pct
    balance_data["cash_reserve"] = reserve
    balance_data["investable_cash"] = investable
    balance_data["balance_breakdown"] = {
        "deposit": entr,
        "deposit_adjusted": entr_adjusted,
        "holding_invested": holding_invested,
        "d2_deposit": d2,
        "stock_eval_api": stock_eval_api,
        "stock_eval_holdings_sum": stock_eval_sum,
        "stock_eval": stock_eval,
        "stale_api_stock_eval": stale_api_stock,
        "holding_count": holding_count,
        "deposit_asset_eval": aset_evlt,
        "total_asset": total_asset,
        "effective_total_asset": effective_total,
        "total_asset_stale": total_stale,
        "cash_reserve_pct": pct,
        "cash_reserve": reserve,
        "investable_cash": investable,
        "investable_before_d2_cap": investable_raw,
        "d2_cap_applied": d2_cap_applied,
        "computed_deposit_plus_stock": computed_total,
        "total_asset_gap": total_gap,
        "db_cash_snapshot": cash_snapshot,
    }
    return balance_data


# 계좌 잔고 단기 캐시 (대시보드 자동갱신·API 제한 완화)
_balance_cache: dict = {"at": 0.0, "data": None}
BALANCE_CACHE_SEC = 60
BALANCE_STALE_MAX_SEC = 300


def _is_usable_balance_cache(data: dict | None) -> bool:
    return bool(data and data.get("_api_connected"))


def _return_stale_balance(cached: dict, reason: str = "") -> dict:
    stale = dict(cached)
    stale["_cached"] = True
    stale["_stale"] = True
    if reason:
        stale["_refresh_note"] = reason
    logger.debug(f"🌐 [API] 계좌 조회 — 캐시 데이터 사용 ({reason})")
    return enrich_balance_cash_reserve(stale)


def _empty_balance_error(account_number: str, account_type: str, err: str = "") -> dict:
    return {
        "acnt_nm": "",
        "brch_nm": "",
        "acnt_no": account_number,
        "acnt_type": account_type,
        "entr": "0",
        "d2_entra": "0",
        "tot_est_amt": "0",
        "aset_evlt_amt": "0",
        "tot_pur_amt": "0",
        "prsm_dpst_aset_amt": "0",
        "tot_grnt_sella": "0",
        "tdy_lspft_amt": "0",
        "invt_bsamt": "0",
        "lspft_amt": "0",
        "tdy_lspft": "0",
        "lspft2": "0",
        "lspft": "0",
        "tdy_lspft_rt": "0.00",
        "lspft_ratio": "0.00",
        "lspft_rt": "0.00",
        "_data_source": "API_ERROR",
        "_api_connected": False,
        "_token_valid": False,
        "_account_type": account_type,
        "_error_detail": err,
    }

# 관심종목 관리용 Pydantic 모델들
class WatchlistAddRequest(BaseModel):
    stock_code: str
    stock_name: str
    notes: Optional[str] = None

class WatchlistToggleRequest(BaseModel):
    stock_code: str
    is_active: bool


class ChartTrendLineRequest(BaseModel):
    i1: float
    p1: float
    i2: float
    p2: float


class ChartDrawingsRequest(BaseModel):
    price_lines: List[float] = Field(default_factory=list)
    trend_lines: List[ChartTrendLineRequest] = Field(default_factory=list)


class StrategyConfigureRequest(BaseModel):
    strategy_type: str  # MOMENTUM, DISPARITY, BOLLINGER, RSI
    parameters: dict

class StrategyToggleRequest(BaseModel):
    strategy_id: int
    is_enabled: bool

@app.post("/conditions/toggle")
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


@app.get("/favicon.ico", include_in_schema=False)
async def favicon_ico():
    """브라우저 기본 favicon 요청."""
    return RedirectResponse(url="/static/favicon.svg")


@app.get("/health")
async def health_check():
    """서버 생존 확인 — 키움 API 호출 없이 즉시 응답."""
    return {"ok": True, "ts": kst_now_iso()}


class LoginRequest(BaseModel):
    username: str
    password: str
    register_device: bool = False


@app.get("/login")
async def login_page(request: Request):
    """로그인 화면. 이미 세션이 있거나 등록된 기기면 메인으로."""
    if not Config.AUTH_ENABLED or session_username(request.session):
        return RedirectResponse(url="/")
    return FileResponse(os.path.join(static_dir, "login.html"))


@app.get("/go/chart")
async def go_chart_page():
    """텔레그램용 차트 바로가기 — 로그인 없이 Chrome/외부 브라우저 유도."""
    return FileResponse(os.path.join(static_dir, "go_chart.html"))


@app.post("/auth/login")
async def auth_login(body: LoginRequest, request: Request):
    """아이디/비밀번호 검증 후 세션 발급 (기본 6시간)."""
    if not Config.AUTH_ENABLED:
        return {"ok": True, "auth_disabled": True}
    forwarded = (
        request.headers.get("cf-connecting-ip")
        or (request.headers.get("x-forwarded-for") or "").split(",")[0]
    ).strip()
    client_ip = forwarded or (request.client.host if request.client else "unknown")
    locked = login_locked_seconds(client_ip)
    if locked:
        raise HTTPException(
            status_code=429,
            detail=f"로그인 실패가 반복되어 잠겼습니다. {locked // 60 + 1}분 후 다시 시도하세요.",
        )
    if not verify_credentials(body.username, body.password):
        record_login_failure(client_ip)
        raise HTTPException(status_code=401, detail="아이디 또는 비밀번호가 올바르지 않습니다.")
    clear_login_failures(client_ip)
    mark_session_login(request.session, body.username.strip())
    response = JSONResponse({"ok": True, "username": body.username.strip()})
    if body.register_device:
        forwarded_proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip()
        response.set_cookie(
            TRUSTED_DEVICE_COOKIE,
            create_trusted_device_token(body.username),
            max_age=TRUSTED_DEVICE_MAX_AGE_SECONDS,
            httponly=True,
            secure=request.url.scheme == "https" or forwarded_proto == "https",
            samesite="lax",
            path="/",
        )
    else:
        response.delete_cookie(TRUSTED_DEVICE_COOKIE, path="/")
    return response


@app.post("/auth/logout")
async def auth_logout_post(request: Request):
    clear_session(request.session)
    response = JSONResponse({"ok": True})
    response.delete_cookie(TRUSTED_DEVICE_COOKIE, path="/")
    return response


@app.get("/auth/logout")
async def auth_logout_get(request: Request):
    clear_session(request.session)
    response = RedirectResponse(url="/login", status_code=302)
    response.delete_cookie(TRUSTED_DEVICE_COOKIE, path="/")
    return response


@app.get("/")
async def root(request: Request):
    """메인 — 미로그인 시 로그인, 로그인 시 자동매매 대시보드."""
    if Config.AUTH_ENABLED and not session_username(request.session):
        return RedirectResponse(url="/login")
    return RedirectResponse(url="/dashboard")

@app.get("/status")
async def status_page():
    """서버 상태 페이지로 리다이렉트"""
    return RedirectResponse(url="/static/server_status.html")

@app.get("/dashboard")
async def dashboard_page():
    """통합 대시보드 페이지로 리다이렉트"""
    return RedirectResponse(url="/static/dashboard.html")

@app.get("/glossary")
async def glossary_page():
    """용어정리 페이지"""
    return RedirectResponse(url="/static/glossary.html")

@app.get("/analysis")
async def analysis_page(request: Request):
    """기본적분석 마트 조회 페이지"""
    qs = request.url.query
    dest = f"/static/analysis.html?{qs}" if qs else "/static/analysis.html"
    return RedirectResponse(url=dest)

@app.get("/theme-map")
async def theme_map_page():
    """분석 페이지의 테마 탭."""
    return RedirectResponse(url="/static/analysis.html?view=theme")

@app.get("/indicators")
async def indicators_page():
    """분석 페이지의 지표 탭."""
    return RedirectResponse(url="/static/analysis.html?view=indicators")

@app.get("/chart-orderbook")
async def chart_orderbook_page(request: Request):
    """분석 페이지의 차트/호가 탭."""
    qs = request.url.query
    base = "/static/analysis.html?view=chart"
    return RedirectResponse(url=f"{base}&{qs}" if qs else base)

@app.get("/verify")
async def verify_page(request: Request):
    """자동매매 검증 페이지"""
    qs = request.url.query
    dest = f"/static/verify.html?{qs}" if qs else "/static/verify.html"
    return RedirectResponse(url=dest)

@app.get("/exit-replay")
async def exit_replay_page():
    """단일 종목 청산 규칙 역사 시뮬레이션 페이지"""
    return RedirectResponse(url="/static/exit_replay.html")

@app.get("/ladder")
async def ladder_page(request: Request):
    """RSI 저점 매수사다리(-5%) 감시 페이지"""
    qs = request.url.query
    return RedirectResponse(url="/static/ladder.html" + (f"?{qs}" if qs else ""))

@app.get("/sell-ladder")
async def sell_ladder_page(request: Request):
    """매도사다리(가격 도달·이평 이탈) 설정 페이지"""
    qs = request.url.query
    return RedirectResponse(url="/static/sell_ladder.html" + (f"?{qs}" if qs else ""))

@app.get("/api-explorer")
async def api_explorer_page():
    """엔드포인트 목록·호출 확인 페이지"""
    return RedirectResponse(url="/static/api_explorer.html")

@app.get("/api/stock-exit-replay")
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


@app.get("/api/strategy-day-verify/conditions")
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


@app.get("/api/strategy-day-verify")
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


@app.get("/verification/trades")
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

@app.get("/verification/chart")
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

@app.get("/telegram/status")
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


@app.get("/telegram/condition-alerts")
async def get_condition_alert_configs():
    return {"items": _list_condition_alert_configs()}


@app.post("/telegram/condition-alerts")
async def create_condition_alert_config(request: ConditionAlertConfigRequest):
    return _save_condition_alert_config(None, request)


@app.put("/telegram/condition-alerts/{config_id}")
async def update_condition_alert_config(
    config_id: int,
    request: ConditionAlertConfigRequest,
):
    return _save_condition_alert_config(config_id, request)


@app.delete("/telegram/condition-alerts/{config_id}")
async def remove_condition_alert_config(config_id: int):
    from utils.condition_alert_scheduler import delete_condition_alert_config

    if not delete_condition_alert_config(config_id):
        raise HTTPException(status_code=404, detail="조건식 알림 설정을 찾을 수 없습니다.")
    return {"success": True}


@app.post("/telegram/condition-alerts/{config_id}/run")
async def run_condition_alert_config_now(config_id: int):
    scheduler = getattr(app.state, "condition_alert_scheduler", None)
    if scheduler is None:
        raise HTTPException(status_code=503, detail="조건식 알림 스케줄러가 준비되지 않았습니다.")
    try:
        return await scheduler.run_config(config_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("조건식 알림 즉시 실행 실패 (config_id=%s)", config_id)
        raise HTTPException(status_code=500, detail="조건식 알림 실행 중 오류가 발생했습니다.") from exc


@app.post("/telegram/send-now")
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


@app.get("/telegram/price-alerts")
async def get_telegram_price_alerts():
    from utils.telegram_price_alerts import list_price_alerts

    return {"items": list_price_alerts()}


@app.post("/telegram/price-alerts")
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


@app.delete("/telegram/price-alerts/{alert_id}")
async def delete_telegram_price_alert(alert_id: int):
    from utils.telegram_price_alerts import delete_price_alert

    if not delete_price_alert(alert_id):
        raise HTTPException(status_code=404, detail="가격 알림을 찾을 수 없습니다.")
    return {"success": True}


@app.get("/api")
async def api_info():
    """API 정보 엔드포인트"""
    return {
        "message": "키움증권 조건식 모니터링 시스템 API",
        "version": "1.0.0",
        "docs": "/docs",
        "explorer": "/api-explorer",
        "openapi": "/openapi.json",
    }


@app.get("/signals/pending")
async def get_pending_signals(limit: int = 100, status: str = "PENDING", skip_price: bool = False):
    """매수대기(PENDING) 신호 목록 조회. status=ALL|WATCHING|PENDING 등, skip_price=True면 현재가 조회 생략"""
    try:
        logger.info(f"[PENDING_API] request: limit={limit} status={status} skip_price={skip_price}")
        items = []
        for db in get_db():
            session: Session = db
            # 디버그: 전체/페딩 카운트 로깅
            total_all = session.query(PendingBuySignal).count()
            total_pending = session.query(PendingBuySignal).filter(PendingBuySignal.status == "PENDING").count()
            logger.info(f"[PENDING_API] DB URL={Config.DATABASE_URL} total_all={total_all} total_pending={total_pending}")

            q = session.query(PendingBuySignal)
            if status.upper() != "ALL":
                q = q.filter(PendingBuySignal.status == status.upper())
            rows = q.order_by(PendingBuySignal.detected_at.desc()).limit(limit).all()
            logger.info(f"[PENDING_API] rows fetched={len(rows)}")
            
            # 자동매매 설정을 미리 조회 (반복문 밖으로 이동)
            auto_trade_settings = get_auto_trade_settings_row(session)
            max_invest_amount = auto_trade_settings.max_invest_amount if auto_trade_settings else 100000
            
            for i, r in enumerate(rows):
                # Position 조회
                position = session.query(Position).filter(Position.signal_id == r.id).first()
                
                # ⚠️ API 호출 제한으로 인해 현재가 조회 기본값을 skip_price=True로 변경
                # DB에 저장된 target_price를 우선 사용
                current_price = getattr(r, "target_price", 0) or 0
                
                # skip_price=False인 경우에만 API 호출 (수동 요청 시)
                if not skip_price and current_price == 0:
                    try:
                        current_price = await kiwoom_api.get_current_price(r.stock_code)
                        logger.debug(f"[PENDING_API] 현재가 조회 성공: {r.stock_code} = {current_price}")
                    except Exception as e:
                        logger.warning(f"[PENDING_API] 현재가 조회 실패 {r.stock_code}: {e}")
                        current_price = 0
                
                # 매수 수량 계산
                target_quantity = max_invest_amount // current_price if current_price and current_price > 0 else 0
                if target_quantity < 1:
                    target_quantity = 1
                
                # 매수 금액 계산
                target_amount = target_quantity * current_price if current_price and current_price > 0 else 0
                
                # Signal 기본 정보
                signal_data = {
                    "id": r.id,
                    "condition_id": r.condition_id,
                    "stock_code": r.stock_code,
                    "stock_name": r.stock_name,
                    "detected_at": utc_naive_to_api_iso(r.detected_at),
                    "status": r.status,
                    "signal_type": getattr(r, "signal_type", "condition"),
                    "failure_reason": getattr(r, "failure_reason", None),
                    "target_price": getattr(r, "target_price", None),
                    "current_price": current_price,
                    "target_quantity": target_quantity,
                    "target_amount": target_amount,
                    "additional_data": getattr(r, "additional_data", None),
                }
                
                # Position 정보 추가
                if position:
                    signal_data["position"] = {
                        "id": position.id,
                        "buy_price": position.buy_price,
                        "buy_quantity": position.buy_quantity,
                        "buy_amount": position.buy_amount,
                        "current_price": position.current_price or position.buy_price,
                        "stop_loss_price": position.stop_loss_price,
                        "take_profit_price": position.take_profit_price,
                        "status": position.status,
                        "actual_buy_amount": getattr(position, 'actual_buy_amount', None),
                        "current_profit_loss": position.current_profit_loss,
                        "current_profit_loss_rate": position.current_profit_loss_rate,
                        "buy_time": utc_naive_to_api_iso(position.buy_time),
                    }
                
                items.append(signal_data)
        payload = {"items": items, "total": len(items), "_debug": {"db": Config.DATABASE_URL, "limit": limit, "status": status}}
        logger.info(f"[PENDING_API] response total={payload['total']}")
        return payload
    except Exception as e:
        logger.error(f"매수대기 신호 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="매수대기 신호 조회 실패")

@app.get("/trading/settings")
async def get_trading_settings():
    """자동매매 설정 조회"""
    try:
        for db in get_db():
            session: Session = db
            settings = get_auto_trade_settings_row(session, create_default=True)

            result = {f: getattr(settings, f, None) for f in AUTO_TRADE_FIELDS}
            result["updated_at"] = settings.updated_at.isoformat() if settings.updated_at else None
            result["screener_candidate_limit"] = Config.SCREENER_CANDIDATE_LIMIT
            result["scan_target_total_limit"] = Config.SCAN_TARGET_TOTAL_LIMIT
            result["sangtta_candidate_limit"] = Config.SANGTTA_CANDIDATE_LIMIT
            result["screener_min_change_rate"] = Config.SCREENER_MIN_CHANGE_RATE
            result["screener_max_change_rate"] = Config.SCREENER_MAX_CHANGE_RATE
            result["screener_min_trade_amount_eok"] = Config.SCREENER_MIN_TRADE_AMOUNT_EOK
            return result
    except Exception as e:
        logger.error(f"자동매매 설정 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="자동매매 설정 조회 실패")

@app.get("/trading/readiness")
async def get_trading_readiness():
    """자동매매 파이프라인 준비 상태 (장외 점검용)."""
    try:
        settings = None
        for db in get_db():
            settings = get_auto_trade_settings_row(db)
            break

        mock = Config.KIWOOM_USE_MOCK_ACCOUNT
        acct = Config.KIWOOM_MOCK_ACCOUNT_NUMBER if mock else Config.KIWOOM_ACCOUNT_NUMBER
        token_ok = bool(kiwoom_api.token_manager.get_valid_token() or kiwoom_api.authenticate())

        daily_halt = check_daily_limits(settings) if settings else None
        checks = {
            "api_authenticated": token_ok,
            "account_configured": bool(acct),
            "settings_exist": settings is not None,
            "buy_conditions_set": has_buy_conditions(settings) if settings else False,
            "auto_trade_enabled": bool(settings and settings.is_enabled),
            "in_trade_hours": in_trade_hours(settings) if settings else False,
            "is_trading_day": is_krx_trading_day(),
            "trading_day_block_reason": trading_day_block_reason(),
            "allows_new_buy": allows_new_buy(settings) if settings else False,
            "new_buy_block_reason": new_buy_block_reason(settings) if settings else None,
            "daily_limit_ok": daily_halt is None,
            "scanner_running": auto_trade_scanner.is_session_active(),
            "scanner_loop_alive": auto_trade_scanner.is_running,
            "buy_executor_running": buy_order_executor.is_session_active(),
            "buy_loop_alive": buy_order_executor.is_running,
            "stop_loss_running": stop_loss_manager.is_monitoring_active(),
            "stop_loss_loop_alive": stop_loss_manager.monitoring_task_running(),
        }
        phase2 = {
            "entry_gate": bool(settings and settings.use_entry_gate),
            "pyramiding": bool(settings and (settings.sizing_method or "").upper() == "PYRAMIDING"),
            "daily_limits": bool(settings and (settings.daily_loss_limit or settings.daily_profit_target)),
            "order_method": (settings.order_method if settings else "MARKET") or "MARKET",
        }
        ready = (
            checks["api_authenticated"]
            and checks["account_configured"]
            and checks["settings_exist"]
            and checks["buy_conditions_set"]
            and checks["daily_limit_ok"]
        )
        return {
            "ready": ready,
            "checks": checks,
            "phase2": phase2,
            "today_realized_pnl": get_today_realized_pnl(),
            "daily_halt_reason": daily_halt,
            "mock_mode": mock,
            "timestamp": kst_now_iso(),
        }
    except Exception as e:
        logger.error(f"자동매매 readiness 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="readiness 조회 실패")

@app.get("/trading/activity-log")
async def get_trading_activity_log(limit: int = 80):
    """자동매매 실시간 활동 로그 + 실행 상태."""
    try:
        settings = None
        for db in get_db():
            settings = get_auto_trade_settings_row(db)
            break

        scan = auto_trade_scanner.get_status()
        daily_halt = check_daily_limits(settings) if settings else None
        session_window = (
            linked_trading_session_window_str(settings) if settings else None
        )
        from utils.api_traffic_guard import get_traffic_status
        scan_load = scan.get("scan_load") or auto_trade_scanner.get_scan_load()
        runtime = {
            "auto_trade_enabled": bool(settings and settings.is_enabled),
            "in_trade_hours": in_trade_hours(settings) if settings else False,
            "in_linked_session": in_linked_trading_session(settings) if settings else False,
            "linked_session_window": session_window,
            "stop_loss_session_window": stop_loss_monitoring_window_str(),
            "in_stop_loss_session": is_stop_loss_monitoring_session(settings),
            "trade_start_time": settings.trade_start_time if settings else None,
            "trade_end_time": settings.trade_end_time if settings else None,
            "is_trading_day": is_krx_trading_day(),
            "trading_day_block_reason": trading_day_block_reason(),
            "allows_new_buy": allows_new_buy(settings) if settings else False,
            "new_buy_block_reason": new_buy_block_reason(settings) if settings else None,
            "scanner_running": auto_trade_scanner.is_session_active(),
            "scanner_loop_alive": auto_trade_scanner.is_running,
            "buy_executor_running": buy_order_executor.is_session_active(),
            "buy_loop_alive": buy_order_executor.is_running,
            "stop_loss_running": stop_loss_manager.is_monitoring_active(),
            "stop_loss_loop_alive": stop_loss_manager.monitoring_task_running(),
            "last_sync_at": (
                stop_loss_manager._last_cycle_at.isoformat()
                if getattr(stop_loss_manager, "_last_cycle_at", None)
                else None
            ),
            "monitor_interval_sec": stop_loss_manager.monitoring_interval,
            "last_scan_at": scan.get("last_scan_at"),
            "last_scan_targets": scan.get("last_scan_targets", 0),
            "last_scan_created": scan.get("last_scan_created", 0),
            "last_scan_by_strategy": scan.get("last_scan_by_strategy") or {},
            "last_scan_duration_sec": scan_load.get("last_scan_duration_sec"),
            "scan_interval_sec": scan.get("scan_interval_sec", 120),
            "scan_load": scan_load,
            "daily_halt_reason": daily_halt,
            "today_realized_pnl": get_today_realized_pnl(),
            "mock_mode": Config.KIWOOM_USE_MOCK_ACCOUNT,
        }
        traffic = get_traffic_status()
        return {
            "runtime": runtime,
            "events": merge_activity_events(
                activity_log.get_recent(min(max(limit, 1), 200)),
                min(max(limit, 1), 200),
            ),
            "api_rate_limit": api_rate_limiter.get_status_info(),
            "api_traffic": traffic,
            "timestamp": kst_now_iso(),
        }
    except Exception as e:
        logger.error(f"활동 로그 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="활동 로그 조회 실패")

@app.post("/trading/settings")
async def save_trading_settings(req: TradingSettingsRequest):
    """자동매매 설정 저장"""
    # Debug: log incoming payload and which fields were provided by client
    try:
        logger.info(f"[SETTINGS] save_trading_settings called; provided_fields={getattr(req, 'model_fields_set', None)}")
        try:
            # Pydantic v2: model_dump returns dict of all fields (including None)
            logger.debug(f"[SETTINGS] payload dump: {req.model_dump()}")
        except Exception:
            logger.debug("[SETTINGS] payload dump unavailable")
    except Exception:
        # non-fatal logging failure; continue
        pass
    try:
        resumed_daily_halt = False
        enabled_after_save = bool(getattr(req, "is_enabled", False))
        result: dict = {}
        for db in get_db():
            session: Session = db
            settings = get_auto_trade_settings_row(session)
            if not settings:
                settings = AutoTradeSettings(account_mode=get_account_mode())
                session.add(settings)

            # 전달된 값만 반영 (None은 기존값 유지, 수익잠금은 요청에 포함된 null로 비활성화)
            fields_set = getattr(req, "model_fields_set", None) or set()
            old_loss_limit = settings.daily_loss_limit
            old_profit_target = settings.daily_profit_target
            text_fields = {
                "watchlist_codes", "screener_condition_names", "screener_verify_condition_names",
                "sangtta_condition_names", "sangtta_verify_condition_names",
                "breakout_condition_names", "breakout_verify_condition_names",
                "fractal_condition_names", "fractal_verify_condition_names",
                "ma1592_condition_names",
                "rwm_condition_names", "rwm_manual_codes", "rwm_params",
            }
            bool_fields = {"is_enabled", "liquidate_before_close", "use_entry_gate",
                           "require_above_open", "require_above_vwap",
                           "include_leverage", "include_inverse", "include_double_inverse",
                           "use_breakout", "use_jongga", "use_fractal", "use_ma1592", "jongga_pig_split",
                           "use_legacy", "use_sangtta",
                           "breakout_entry_hard", "breakout_entry_soft", "breakout_entry_hold",
                           "breakout_require_ma20_cross", "breakout_require_program_net",
                           "legacy_ema_exit_enabled",
                           "market_risk_enabled",
                           "market_risk_block_legacy", "market_risk_block_sangtta",
                           "market_risk_block_breakout", "market_risk_block_jongga",
                           "market_risk_block_fractal", "market_risk_block_ma1592",
                           "market_surge_enabled",
                           "market_surge_block_legacy", "market_surge_block_sangtta",
                           "market_surge_block_breakout",
                           "market_surge_block_jongga", "market_surge_block_fractal",
                           "market_surge_block_ma1592",
                           "crash_sync_block_enabled",
                           "fractal_liquidate_before_close", "fractal_invalidation_100ema",
                           "ma1592_require_ma_slope_up", "ma1592_require_bullish_candle",
                           "ma1592_flatten_eod",
                           "use_rwm_bowl", "rwm_manual_daily_report",
                           "market_risk_block_rwm_bowl", "market_surge_block_rwm_bowl"}
            for f in AUTO_TRADE_FIELDS:
                if not hasattr(req, f):
                    continue
                val = getattr(req, f)
                if f in text_fields and f in fields_set:
                    setattr(settings, f, val if val else None)
                elif f in bool_fields and f in fields_set:
                    setattr(settings, f, bool(val))
                elif val is not None:
                    setattr(settings, f, val)
                elif f in (
                    "profit_lock_trigger", "profit_lock_floor",
                    "legacy_rsi_min", "legacy_rsi_max",
                ) and f in fields_set:
                    setattr(settings, f, None)
            if "rwm_manual_codes" in fields_set:
                from utils.rwm_bowl import DEFAULT_PARAMS as _RWM_P, parse_code_list
                _codes = parse_code_list(settings.rwm_manual_codes)
                _cap = int(_RWM_P.get("max_manual_codes") or 50)
                if len(_codes) > _cap:
                    raise HTTPException(
                        status_code=400,
                        detail=f"RWM 수동 종목은 최대 {_cap}개입니다 (입력 {len(_codes)}개)",
                    )
                settings.rwm_manual_codes = ",".join(_codes) or None
            if "rwm_params" in fields_set and settings.rwm_params:
                import json as _json_mod
                try:
                    _adv = _json_mod.loads(settings.rwm_params)
                    if not isinstance(_adv, dict):
                        raise ValueError("object required")
                except ValueError:
                    raise HTTPException(status_code=400, detail="RWM 고급 파라미터는 JSON 객체여야 합니다")
            if settings.breakout_level_mode not in (
                "prev_high", "n_day_high", "prev_bar_high", "n_bar_high",
            ):
                settings.breakout_level_mode = "prev_high"
            if str(getattr(settings, "market_risk_index", "") or "").lower() not in (
                "kospi", "kosdaq", "either", "both", "per_market",
            ):
                settings.market_risk_index = "kospi"
            if str(getattr(settings, "market_surge_index", "") or "").lower() not in (
                "kospi", "kosdaq", "either", "both", "per_market",
            ):
                settings.market_surge_index = "either"
            if getattr(settings, "market_risk_max_buys_per_strategy", None) is None:
                settings.market_risk_max_buys_per_strategy = 2
            try:
                settings.market_risk_max_buys_per_strategy = max(
                    0, int(settings.market_risk_max_buys_per_strategy)
                )
            except (TypeError, ValueError):
                settings.market_risk_max_buys_per_strategy = 2
            if getattr(settings, "market_surge_max_buys_per_strategy", None) is None:
                settings.market_surge_max_buys_per_strategy = 0
            try:
                settings.market_surge_max_buys_per_strategy = max(
                    0, int(settings.market_surge_max_buys_per_strategy)
                )
            except (TypeError, ValueError):
                settings.market_surge_max_buys_per_strategy = 0
            try:
                settings.overnight_keep_slots = max(
                    0, min(20, int(getattr(settings, "overnight_keep_slots", None) or 3)),
                )
            except (TypeError, ValueError):
                settings.overnight_keep_slots = 3
            try:
                settings.overnight_max_per_strategy = max(
                    1, min(5, int(getattr(settings, "overnight_max_per_strategy", None) or 1)),
                )
            except (TypeError, ValueError):
                settings.overnight_max_per_strategy = 1
            if getattr(settings, "legacy_ema_exit_enabled", None) is None:
                settings.legacy_ema_exit_enabled = True
            try:
                settings.legacy_ema_exit_period = max(
                    5, min(300, int(getattr(settings, "legacy_ema_exit_period", None) or 90)),
                )
            except (TypeError, ValueError):
                settings.legacy_ema_exit_period = 90
            try:
                settings.legacy_ema_exit_soft_min = max(
                    1, min(60, int(getattr(settings, "legacy_ema_exit_soft_min", None) or 10)),
                )
            except (TypeError, ValueError):
                settings.legacy_ema_exit_soft_min = 10
            try:
                settings.legacy_ema_exit_band_pct = max(
                    0.0, min(10.0, float(
                        getattr(settings, "legacy_ema_exit_band_pct", None)
                        if getattr(settings, "legacy_ema_exit_band_pct", None) is not None
                        else 1.0
                    )),
                )
            except (TypeError, ValueError):
                settings.legacy_ema_exit_band_pct = 1.0
            if float(settings.struct_break_hard_pct or 0) < float(settings.struct_break_soft_pct or 0):
                settings.struct_break_hard_pct = settings.struct_break_soft_pct
            lo = float(settings.sangtta_change_min if settings.sangtta_change_min is not None else 12.0)
            hi = float(settings.sangtta_change_max if settings.sangtta_change_max is not None else 15.0)
            if hi < lo:
                lo, hi = hi, lo
            settings.sangtta_change_min = lo
            settings.sangtta_change_max = hi
            if (settings.sizing_method or "").upper() == "PYRAMIDING":
                from utils.auto_trade_engine import normalize_pyramid_amounts
                strong_amt, weak_amt = normalize_pyramid_amounts(
                    settings.initial_min_amount, settings.initial_max_amount,
                )
                settings.initial_min_amount = strong_amt
                settings.initial_max_amount = weak_amt
            settings.updated_at = datetime.utcnow()

            # 일일 손실/이익 한도를 완화해 당일 손익이 다시 허용되면 자동 재개
            # (한도 도달로 OFF된 뒤 한도만 올린 경우·잔존 OFF — 순수 수동 OFF는 제외)
            if should_resume_after_daily_limit_change(
                old_loss_limit=old_loss_limit,
                old_profit_target=old_profit_target,
                new_loss_limit=settings.daily_loss_limit,
                new_profit_target=settings.daily_profit_target,
                pnl=get_today_realized_pnl(),
                currently_enabled=bool(settings.is_enabled),
            ):
                settings.is_enabled = True
                resumed_daily_halt = True
                from utils.auto_trade_engine import clear_daily_limit_halt
                clear_daily_limit_halt()
                logger.info(
                    "[SETTINGS] 일일 한도 완화/잔존 OFF 해제 → 자동매매 자동 재개 "
                    f"(손실한도 {old_loss_limit}→{settings.daily_loss_limit}, "
                    f"이익목표 {old_profit_target}→{settings.daily_profit_target})"
                )

            from managers.stop_loss_manager import stop_loss_manager
            from managers.buy_order_executor import buy_order_executor
            synced = stop_loss_manager.propagate_exit_settings_to_holdings(session)
            session.commit()
            stop_loss_manager.invalidate_settings_cache()
            buy_order_executor.invalidate_settings_cache()

            result = {f: getattr(settings, f, None) for f in AUTO_TRADE_FIELDS}
            if synced:
                result["positions_exit_synced"] = synced
            if resumed_daily_halt:
                result["resumed_from_daily_halt"] = True

            enabled_after_save = bool(settings.is_enabled)

        # UI의 자동매매 ON/OFF를 실제 실행기 상태에 반영 (세션 종료 후 호출)
        try:
            await apply_auto_trade_state(enabled_after_save)
            if resumed_daily_halt:
                log_activity(
                    "SYSTEM",
                    "일일 한도 완화로 자동매매 재개 — 스캐너·매수 재기동",
                    "info",
                )
        except Exception as e:
            logger.error(f"자동매매 상태 적용 실패: {e}")

        result["message"] = (
            "일일 한도 완화로 자동매매를 다시 시작했습니다."
            if resumed_daily_halt
            else "자동매매 설정이 저장되었습니다."
        )
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"자동매매 설정 저장 오류: {e}")
        raise HTTPException(status_code=500, detail="자동매매 설정 저장 실패")


class KrxHolidayRequest(BaseModel):
    holiday_date: str  # YYYY-MM-DD
    name: str
    is_closed: Optional[bool] = True


class AnalysisFavoriteRequest(BaseModel):
    stock_name: str = Field(default="", max_length=100)
    folder_id: Optional[int] = None


class AnalysisFavoriteFolderRequest(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    sort_order: Optional[int] = None


class AnalysisFavoriteFolderPatchRequest(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=80)
    sort_order: Optional[int] = None


class AnalysisFavoriteMoveRequest(BaseModel):
    folder_id: Optional[int] = None
    stock_name: Optional[str] = Field(default=None, max_length=100)


class AnalysisMemoRequest(BaseModel):
    content: str = Field(min_length=1, max_length=5000)


class RecentPageVisitRequest(BaseModel):
    url: str = Field(min_length=1, max_length=2048)
    title: str = Field(min_length=1, max_length=160)


def _analysis_username(request: Request) -> str:
    return (session_username(request.session) or "default")[:120]


def _recent_page_parts(value: str) -> Tuple[str, str]:
    try:
        parsed = urlsplit(value)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="페이지 주소가 올바르지 않습니다") from exc
    if (
        parsed.scheme
        or parsed.netloc
        or not parsed.path.startswith("/")
        or parsed.path.startswith("//")
        or parsed.fragment
        or any(ord(char) < 32 for char in value)
    ):
        raise HTTPException(status_code=400, detail="페이지 주소가 올바르지 않습니다")

    params = parse_qs(parsed.query, keep_blank_values=True)
    if (
        parsed.path in {"/", "/dashboard", "/static/dashboard.html"}
        and not (
            parsed.path in {"/dashboard", "/static/dashboard.html"}
            and bool(params.get("tab"))
        )
    ) or parsed.path in {
        "/static/login.html",
        "/static/sample-classic.html",
        "/static/sample-hts.html",
    } or params.get("embed", [None])[0] == "1":
        raise HTTPException(status_code=400, detail="기록할 수 없는 페이지입니다")

    page_key = parsed.path
    if parsed.path in {"/analysis", "/static/analysis.html"}:
        view = params.get("view", [None])[0]
        if view:
            page_key = f"{page_key}?view={view}"
    elif parsed.path in {"/dashboard", "/static/dashboard.html"}:
        selected = [
            f"{key}={params[key][0]}"
            for key in ("tab", "sub", "cand")
            if params.get(key)
        ]
        if selected:
            page_key = f"{page_key}?{'&'.join(selected)}"

    return f"{parsed.path}{'?' + parsed.query if parsed.query else ''}", page_key


def _recent_page_payload(row: RecentPage) -> Dict[str, Any]:
    return {
        "url": row.url,
        "title": row.title,
        "visitCount": row.visit_count,
        "visitedAt": int(row.visited_at.replace(tzinfo=timezone.utc).timestamp() * 1000),
    }


@app.get("/api/recent-pages")
def get_recent_pages(request: Request, db: Session = Depends(get_db)):
    rows = (
        db.query(RecentPage)
        .filter(RecentPage.username == _analysis_username(request))
        .order_by(RecentPage.visit_count.desc(), RecentPage.visited_at.desc())
        .limit(30)
        .all()
    )
    return {"pages": [_recent_page_payload(row) for row in rows]}


@app.post("/api/recent-pages")
def record_recent_page(
    body: RecentPageVisitRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    url, page_key = _recent_page_parts(body.url)
    username = _analysis_username(request)
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    filters = (RecentPage.username == username, RecentPage.page_key == page_key)
    values = {
        RecentPage.url: url,
        RecentPage.title: body.title.strip() or url,
        RecentPage.visited_at: now,
    }
    update_values = dict(values)
    update_values[RecentPage.visit_count] = RecentPage.visit_count + 1

    updated = db.query(RecentPage).filter(*filters).update(
        update_values,
        synchronize_session=False,
    )
    if updated:
        db.commit()
    else:
        db.add(
            RecentPage(
                username=username,
                page_key=page_key,
                url=url,
                title=body.title.strip() or url,
                visit_count=1,
                visited_at=now,
            )
        )
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            updated = db.query(RecentPage).filter(*filters).update(
                update_values,
                synchronize_session=False,
            )
            if not updated:
                raise HTTPException(status_code=500, detail="페이지 방문 기록을 저장하지 못했습니다")
            db.commit()

    rows = (
        db.query(RecentPage)
        .filter(RecentPage.username == username)
        .order_by(RecentPage.visited_at.desc(), RecentPage.id.desc())
        .all()
    )
    if len(rows) > 30:
        db.query(RecentPage).filter(
            RecentPage.username == username,
            RecentPage.id.in_([row.id for row in rows[30:]]),
        ).delete(synchronize_session=False)
        db.commit()

    row = db.query(RecentPage).filter(*filters).one()
    return _recent_page_payload(row)


def _analysis_stock_code(stock_code: str) -> str:
    code = stock_code.strip().upper()
    if code.startswith("A"):
        code = code[1:]
    if not re.fullmatch(r"\d{6}", code):
        raise HTTPException(status_code=400, detail="종목코드 형식이 올바르지 않습니다")
    return code


def _analysis_folder_for_user(db: Session, username: str, folder_id: Optional[int]) -> Optional[AnalysisFavoriteFolder]:
    if folder_id is None:
        return None
    folder = db.query(AnalysisFavoriteFolder).filter(
        AnalysisFavoriteFolder.id == folder_id,
        AnalysisFavoriteFolder.username == username,
    ).one_or_none()
    if folder is None:
        raise HTTPException(status_code=404, detail="폴더를 찾을 수 없습니다")
    return folder


def _analysis_folder_payload(row: AnalysisFavoriteFolder) -> Dict[str, Any]:
    return {
        "id": row.id,
        "name": row.name,
        "sort_order": int(row.sort_order or 0),
    }


HOLDINGS_FAVORITE_FOLDER_NAME = "보유종목"
_LEGACY_HOLDINGS_FAVORITE_FOLDER_NAMES = ("보유",)


def _favorite_stock_code(raw: Any) -> Optional[str]:
    code = KiwoomAPI.normalize_stock_code(str(raw or "").strip())
    if not re.fullmatch(r"\d{6}", code or ""):
        return None
    return code


def collect_holding_favorite_items_from_positions(db: Session) -> Dict[str, str]:
    """현재 계좌 모드의 HOLDING 포지션 → {code: name}."""
    mode = get_account_mode()
    rows = (
        db.query(Position)
        .filter(Position.status == "HOLDING", Position.account_mode == mode)
        .all()
    )
    out: Dict[str, str] = {}
    for pos in rows:
        if int(pos.buy_quantity or 0) <= 0:
            continue
        code = _favorite_stock_code(pos.stock_code)
        if not code:
            continue
        out[code] = (pos.stock_name or "").strip()
    return out


def collect_holding_favorite_items_from_balance(balance_data: Optional[Dict[str, Any]]) -> Dict[str, str]:
    """키움 잔고 보유목록 → {code: name}."""
    out: Dict[str, str] = {}
    for h in _active_holdings((balance_data or {}).get("stk_acnt_evlt_prst") or []):
        if not isinstance(h, dict):
            continue
        code = _favorite_stock_code(h.get("stk_cd") or h.get("code"))
        if not code:
            continue
        out[code] = str(h.get("stk_nm") or h.get("stock_name") or "").strip()
    return out


def ensure_holdings_favorite_folder(db: Session, username: str) -> AnalysisFavoriteFolder:
    """기본 '보유종목' 폴더 보장. 예전 '보유' 폴더가 있으면 이름을 승계."""
    folder = (
        db.query(AnalysisFavoriteFolder)
        .filter(
            AnalysisFavoriteFolder.username == username,
            AnalysisFavoriteFolder.name == HOLDINGS_FAVORITE_FOLDER_NAME,
        )
        .one_or_none()
    )
    if folder is None:
        for legacy_name in _LEGACY_HOLDINGS_FAVORITE_FOLDER_NAMES:
            legacy = (
                db.query(AnalysisFavoriteFolder)
                .filter(
                    AnalysisFavoriteFolder.username == username,
                    AnalysisFavoriteFolder.name == legacy_name,
                )
                .one_or_none()
            )
            if legacy is not None:
                legacy.name = HOLDINGS_FAVORITE_FOLDER_NAME
                folder = legacy
                break
    if folder is None:
        folder = AnalysisFavoriteFolder(
            username=username,
            name=HOLDINGS_FAVORITE_FOLDER_NAME,
            sort_order=0,
        )
        db.add(folder)
        db.flush()
        # 기본 폴더를 맨 앞에 두기 위해 기존 폴더 sort_order를 한 칸씩 민다
        others = (
            db.query(AnalysisFavoriteFolder)
            .filter(
                AnalysisFavoriteFolder.username == username,
                AnalysisFavoriteFolder.id != folder.id,
            )
            .all()
        )
        for other in others:
            other.sort_order = int(other.sort_order or 0) + 1
    return folder


def sync_holdings_into_favorites(
    db: Session,
    username: str,
    holding_items: Dict[str, str],
) -> int:
    """보유 종목을 '보유종목' 폴더 즐겨찾기에 반영. 추가·이동 건수 반환.

    - 없으면 추가
    - 이미 즐겨찾기에 있으면(다른 폴더 포함) 보유종목 폴더로 이동
    - 보유가 없어도 '보유종목' 기본 폴더는 항상 만든다
    """
    folder = ensure_holdings_favorite_folder(db, username)
    existing = {
        row.stock_code: row
        for row in db.query(AnalysisFavorite).filter(AnalysisFavorite.username == username).all()
    }
    touched = 0
    for code, name in holding_items.items():
        row = existing.get(code)
        if row is not None:
            changed_row = False
            if name and not (row.stock_name or "").strip():
                row.stock_name = name
                changed_row = True
            if row.folder_id != folder.id:
                row.folder_id = folder.id
                changed_row = True
            if changed_row:
                touched += 1
            continue
        row = AnalysisFavorite(
            username=username,
            stock_code=code,
            stock_name=name or "",
            folder_id=folder.id,
        )
        db.add(row)
        existing[code] = row
        touched += 1
    db.commit()
    return touched


async def sync_account_holdings_into_favorites(db: Session, username: str) -> int:
    """포지션 + 키움 잔고 보유를 즐겨찾기(보유종목 폴더)에 반영."""
    items = collect_holding_favorite_items_from_positions(db)
    try:
        token_valid = bool(kiwoom_api.token_manager.get_valid_token())
        if token_valid:
            account_number = (
                config.KIWOOM_MOCK_ACCOUNT_NUMBER
                if config.KIWOOM_USE_MOCK_ACCOUNT
                else config.KIWOOM_ACCOUNT_NUMBER
            )
            balance = await kiwoom_api.get_account_balance(account_number)
            items.update(collect_holding_favorite_items_from_balance(balance))
    except Exception as e:
        logger.warning(f"즐겨찾기 보유종목 동기화 — 잔고 조회 생략: {e}")
    added = sync_holdings_into_favorites(db, username, items)
    if added:
        logger.info(f"즐겨찾기 보유종목 동기화 — {username}: +{added}건")
    return added


@app.get("/api/analysis/preferences")
async def get_analysis_preferences(request: Request, db: Session = Depends(get_db)):
    username = _analysis_username(request)
    try:
        await sync_account_holdings_into_favorites(db, username)
    except Exception as e:
        logger.warning(f"즐겨찾기 보유종목 자동 반영 실패: {e}")
    folders = (
        db.query(AnalysisFavoriteFolder)
        .filter(AnalysisFavoriteFolder.username == username)
        .order_by(AnalysisFavoriteFolder.sort_order.asc(), AnalysisFavoriteFolder.id.asc())
        .all()
    )
    folder_ids = {f.id for f in folders}
    favorites = db.query(AnalysisFavorite).filter(
        AnalysisFavorite.username == username
    ).all()
    memos = db.query(AnalysisMemo).filter(AnalysisMemo.username == username).all()
    return {
        "folders": [_analysis_folder_payload(row) for row in folders],
        "favorites": [
            {
                "code": row.stock_code,
                "name": row.stock_name,
                "folder_id": row.folder_id if row.folder_id in folder_ids else None,
            }
            for row in favorites
        ],
        "memos": {row.stock_code: row.content for row in memos},
    }


@app.post("/api/analysis/favorite-folders")
def create_analysis_favorite_folder(
    body: AnalysisFavoriteFolderRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    username = _analysis_username(request)
    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="폴더 이름을 입력하세요")
    exists = db.query(AnalysisFavoriteFolder).filter(
        AnalysisFavoriteFolder.username == username,
        AnalysisFavoriteFolder.name == name,
    ).one_or_none()
    if exists is not None:
        raise HTTPException(status_code=409, detail="같은 이름의 폴더가 있습니다")
    max_order = db.query(AnalysisFavoriteFolder.sort_order).filter(
        AnalysisFavoriteFolder.username == username
    ).order_by(AnalysisFavoriteFolder.sort_order.desc()).first()
    next_order = int((max_order[0] if max_order else -1) or -1) + 1
    row = AnalysisFavoriteFolder(
        username=username,
        name=name,
        sort_order=body.sort_order if body.sort_order is not None else next_order,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return _analysis_folder_payload(row)


@app.patch("/api/analysis/favorite-folders/{folder_id}")
def patch_analysis_favorite_folder(
    folder_id: int,
    body: AnalysisFavoriteFolderPatchRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    username = _analysis_username(request)
    row = _analysis_folder_for_user(db, username, folder_id)
    assert row is not None
    if body.name is not None:
        name = body.name.strip()
        if not name:
            raise HTTPException(status_code=400, detail="폴더 이름을 입력하세요")
        clash = db.query(AnalysisFavoriteFolder).filter(
            AnalysisFavoriteFolder.username == username,
            AnalysisFavoriteFolder.name == name,
            AnalysisFavoriteFolder.id != folder_id,
        ).one_or_none()
        if clash is not None:
            raise HTTPException(status_code=409, detail="같은 이름의 폴더가 있습니다")
        row.name = name
    if body.sort_order is not None:
        row.sort_order = int(body.sort_order)
    db.commit()
    db.refresh(row)
    return _analysis_folder_payload(row)


@app.delete("/api/analysis/favorite-folders/{folder_id}")
def delete_analysis_favorite_folder(
    folder_id: int,
    request: Request,
    db: Session = Depends(get_db),
):
    username = _analysis_username(request)
    row = _analysis_folder_for_user(db, username, folder_id)
    assert row is not None
    if row.name == HOLDINGS_FAVORITE_FOLDER_NAME:
        raise HTTPException(status_code=400, detail="기본 '보유종목' 폴더는 삭제할 수 없습니다")
    db.query(AnalysisFavorite).filter(
        AnalysisFavorite.username == username,
        AnalysisFavorite.folder_id == folder_id,
    ).update({AnalysisFavorite.folder_id: None}, synchronize_session=False)
    db.delete(row)
    db.commit()
    return {"success": True, "id": folder_id}


@app.put("/api/analysis/favorites/{stock_code}")
def save_analysis_favorite(
    stock_code: str,
    body: AnalysisFavoriteRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    code = _analysis_stock_code(stock_code)
    username = _analysis_username(request)
    folder = _analysis_folder_for_user(db, username, body.folder_id)
    row = db.query(AnalysisFavorite).filter(
        AnalysisFavorite.username == username,
        AnalysisFavorite.stock_code == code,
    ).one_or_none()
    if row is None:
        row = AnalysisFavorite(username=username, stock_code=code)
        db.add(row)
    row.stock_name = body.stock_name.strip()
    if "folder_id" in body.model_fields_set:
        row.folder_id = folder.id if folder is not None else None
    db.commit()
    return {"code": code, "name": row.stock_name, "folder_id": row.folder_id}


@app.patch("/api/analysis/favorites/{stock_code}")
def patch_analysis_favorite(
    stock_code: str,
    body: AnalysisFavoriteMoveRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    code = _analysis_stock_code(stock_code)
    username = _analysis_username(request)
    row = db.query(AnalysisFavorite).filter(
        AnalysisFavorite.username == username,
        AnalysisFavorite.stock_code == code,
    ).one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="즐겨찾기에 없는 종목입니다")
    if "folder_id" in body.model_fields_set:
        folder = _analysis_folder_for_user(db, username, body.folder_id)
        row.folder_id = folder.id if folder is not None else None
    if body.stock_name is not None:
        row.stock_name = body.stock_name.strip()
    db.commit()
    return {"code": code, "name": row.stock_name, "folder_id": row.folder_id}


@app.delete("/api/analysis/favorites/{stock_code}")
def delete_analysis_favorite(
    stock_code: str,
    request: Request,
    db: Session = Depends(get_db),
):
    code = _analysis_stock_code(stock_code)
    deleted = db.query(AnalysisFavorite).filter(
        AnalysisFavorite.username == _analysis_username(request),
        AnalysisFavorite.stock_code == code,
    ).delete(synchronize_session=False)
    db.commit()
    return {"success": True, "deleted": deleted > 0}


@app.put("/api/analysis/memos/{stock_code}")
def save_analysis_memo(
    stock_code: str,
    body: AnalysisMemoRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    code = _analysis_stock_code(stock_code)
    username = _analysis_username(request)
    row = db.query(AnalysisMemo).filter(
        AnalysisMemo.username == username,
        AnalysisMemo.stock_code == code,
    ).one_or_none()
    if row is None:
        row = AnalysisMemo(username=username, stock_code=code, content=body.content)
        db.add(row)
    else:
        row.content = body.content
    db.commit()
    return {"code": code, "content": row.content}


@app.delete("/api/analysis/memos/{stock_code}")
def delete_analysis_memo(
    stock_code: str,
    request: Request,
    db: Session = Depends(get_db),
):
    code = _analysis_stock_code(stock_code)
    deleted = db.query(AnalysisMemo).filter(
        AnalysisMemo.username == _analysis_username(request),
        AnalysisMemo.stock_code == code,
    ).delete(synchronize_session=False)
    db.commit()
    return {"success": True, "deleted": deleted > 0}


@app.get("/trading/holidays")
async def get_trading_holidays(year: Optional[int] = None):
    """KRX 휴장일 목록 (DB). year 생략 시 전체."""
    try:
        from utils.krx_holiday_store import list_holidays
        y = year if year is not None else kst_today().year
        rows = list_holidays(y)
        return {"year": y, "holidays": rows, "count": len(rows)}
    except Exception as e:
        logger.error(f"휴장일 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="휴장일 조회 실패")


@app.post("/trading/holidays")
async def add_trading_holiday(req: KrxHolidayRequest):
    """휴장일 추가·같은 날짜면 이름 갱신."""
    try:
        from utils.krx_holiday_store import add_holiday
        d = datetime.strptime(req.holiday_date.strip()[:10], "%Y-%m-%d").date()
        row = add_holiday(d, req.name.strip() or "휴장", is_closed=req.is_closed is not False)
        return {"message": "휴장일이 저장되었습니다.", "holiday": row}
    except ValueError:
        raise HTTPException(status_code=400, detail="날짜 형식은 YYYY-MM-DD")
    except Exception as e:
        logger.error(f"휴장일 저장 오류: {e}")
        raise HTTPException(status_code=500, detail="휴장일 저장 실패")


@app.delete("/trading/holidays/{holiday_id}")
async def remove_trading_holiday(holiday_id: int):
    try:
        from utils.krx_holiday_store import delete_holiday
        if not delete_holiday(holiday_id):
            raise HTTPException(status_code=404, detail="휴장일을 찾을 수 없습니다")
        return {"message": "휴장일이 삭제되었습니다."}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"휴장일 삭제 오류: {e}")
        raise HTTPException(status_code=500, detail="휴장일 삭제 실패")


@app.get("/fundamentals")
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


@app.get("/fundamentals/summary")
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


@app.get("/fundamentals/{stock_code}")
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


@app.get("/fundamentals/{stock_code}/profile")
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


@app.get("/fundamentals/{stock_code}/research-reports")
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


@app.get("/fundamentals/{stock_code}/drawings")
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


@app.put("/fundamentals/{stock_code}/drawings/{interval}")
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
            )
        except Exception as e:
            logger.debug(f"오늘 일봉 조회 실패 ({stock_code}): {e}")
            return rows, False
        live = _parse_chart_rows(raw)
        _live_daily_cache[code] = (now_ts, live)

    newer = [r for r in live if last_d is None or ((d := row_date(r)) is not None and d > last_d)]
    if not newer:
        return rows, False
    newer.sort(key=lambda r: str(r.get("timestamp") or ""))
    return rows + newer, True


@app.get("/fundamentals/{stock_code}/chart")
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


class ThemeManualMappingRequest(BaseModel):
    stock_code: str
    tag_name: str
    tag_type: str = "theme"
    stock_name: Optional[str] = None


class ThemeManualBulkRequest(BaseModel):
    text: str
    tag_type: str = "theme"


@app.post("/theme-map/refresh")
async def refresh_theme_map(
    top_n: int = 0,
    include_news_keywords: bool = True,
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


@app.post("/theme-map/manual")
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


@app.post("/theme-map/manual/bulk")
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


@app.post("/theme-map/manual/upload")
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


@app.get("/theme-map/tags")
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


@app.get("/theme-map/stocks/{stock_code}/tags")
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


@app.get("/theme-map/stocks/{stock_code}/articles")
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


@app.get("/theme-map/tags/{tag_id}/stocks")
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


@app.get("/theme-map/keywords/today")
async def list_keywords_today(limit: int = 20):
    """스파이크: 오늘의 키워드 TOP."""
    try:
        for db in get_db():
            session: Session = db
            return {"items": get_keywords_today(session, limit=limit)}
        raise HTTPException(status_code=500, detail="DB 연결 실패")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"theme-map keywords 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="theme-map keywords 조회 실패")


@app.get("/theme-map/coverage")
async def theme_map_coverage(
    market: str = "all",
    gap: str = "any",
    q: str = "",
    limit: int = 200,
    offset: int = 0,
):
    """코스피/코스닥 전체 종목 대비 테마·키워드 매핑 커버리지."""
    try:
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
        raise HTTPException(status_code=500, detail="DB 연결 실패")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"theme-map coverage 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="theme-map coverage 조회 실패")


@app.get("/theme-map/batch-status")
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


@app.get("/theme-map/source-cross")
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


@app.get("/indicators/trade/latest")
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


@app.get("/indicators/trade/monthly")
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


@app.get("/indicators/trade/hs-industry-map")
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


@app.put("/indicators/trade/hs-industry-map")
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


@app.post("/indicators/trade/hs-industry-map/bulk")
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


@app.get("/indicators/trade/representative-stock")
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


@app.put("/indicators/trade/representative-stock")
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


@app.delete("/indicators/trade/representative-stock")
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


@app.get("/indicators/trade/stock-monthly")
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


@app.get("/indicators/market-funds")
async def indicators_market_funds(force: bool = False):
    """투자자예탁금·신용융자 일별 추이 (금융투자협회, 백만원, 전 영업일 기준)."""
    try:
        from utils.market_funds import fetch_market_funds

        payload = await asyncio.to_thread(fetch_market_funds, force)
        return {"success": True, **payload}
    except Exception as e:
        logger.error(f"indicators market-funds 오류: {e}")
        raise HTTPException(status_code=502, detail="증시자금 조회 실패")


@app.get("/indicators/index-year")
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


@app.get("/theme-map/keywords/{keyword}/stocks")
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


@app.get("/theme-map/keywords/{keyword}/articles")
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


@app.get("/tags")
async def list_tags_api(limit: int = 100):
    """Phase 1: 태그 목록 API."""
    return await list_theme_map_tags(limit=limit)


@app.get("/tags/{tag_id}/stocks")
async def list_tag_stocks_api(tag_id: int, limit: int = 200):
    """Phase 1: 태그 → 종목 API."""
    return await list_stocks_by_tag_id(tag_id=tag_id, limit=limit)


@app.get("/stocks/{stock_code}/tags")
async def list_stock_tags_api(stock_code: str, limit: int = 50):
    """Phase 1: 종목 → 태그 API."""
    return await list_tags_by_stock(stock_code=stock_code, limit=limit)


@app.get("/keywords/today")
async def list_keywords_today_api(limit: int = 20):
    """Phase 1: 오늘의 키워드 API."""
    return await list_keywords_today(limit=limit)


@app.get("/themes/trade-amount-map")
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


@app.get("/market/indices")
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


@app.get("/batch-status/stock-news-progress")
async def stock_news_progress_api():
    """전체 종목 뉴스/키워드 배치 진행률 (경량 폴링용)."""
    try:
        for db in get_db():
            session: Session = db
            return get_stock_news_progress(session)
        raise HTTPException(status_code=500, detail="DB 연결 실패")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"stock-news-progress 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="stock-news-progress 조회 실패")


@app.get("/batch-status")
async def batch_status_api():
    """Phase 1.6: 테마/뉴스 배치 현황 API."""
    return await theme_map_batch_status()


@app.get("/keywords/{keyword}/stocks")
async def list_keyword_stocks_api(keyword: str, limit: int = 200):
    """Phase 1: 키워드 → 종목 API."""
    return await list_stocks_by_keyword(keyword=keyword, limit=limit)


@app.get("/stocks/{stock_code}/articles")
async def list_stock_articles_api(
    stock_code: str,
    limit: int = 50,
    biz_date: Optional[str] = None,
):
    """Phase 1.6: 종목 → 근거 기사 API."""
    return await list_articles_by_stock_api(stock_code=stock_code, limit=limit, biz_date=biz_date)


@app.get("/keywords/{keyword}/articles")
async def list_keyword_articles_api(
    keyword: str,
    limit: int = 50,
    biz_date: Optional[str] = None,
):
    """Phase 1.6: 키워드 → 근거 기사 API."""
    return await list_articles_by_keyword_api(keyword=keyword, limit=limit, biz_date=biz_date)


@app.get("/conditions/")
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

@app.get("/conditions/{condition_id}/stocks")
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

@app.get("/stocks/{stock_code}/chart")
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


# 모니터링 제어 API
@app.post("/monitoring/start")
async def start_monitoring():
    """(비활성) 예전 조건식 주기 검색 — 대시보드 자동매매 ON을 사용하세요."""
    logger.info("🌐 [API] /monitoring/start 호출 — 거부 (대시보드 자동매매 사용)")
    await condition_monitor.stop_all_monitoring()
    raise HTTPException(
        status_code=400,
        detail="조건식 주기 검색은 중단되었습니다. 대시보드(/dashboard)에서 '자동매매 시작'을 사용하세요.",
    )

@app.post("/monitoring/stop")
async def stop_monitoring():
    """모든 조건식 모니터링 중지"""
    logger.info("🌐 [API] /monitoring/stop 엔드포인트 호출됨")
    try:
        await condition_monitor.stop_all_monitoring()
        logger.info("🌐 [API] 모니터링 중지 성공")
        return {
            "message": "모니터링이 중지되었습니다.",
            "is_running": False,
            "is_monitoring": False
        }
    except Exception as e:
        logger.error(f"🌐 [API] 모니터링 중지 오류: {e}")
        raise HTTPException(status_code=500, detail="모니터링 중지 중 오류가 발생했습니다.")


# ===== 실시간 3분봉 API (WebSocket 체결 집계, API 제한 없음) =====
# ※ 고정 경로(stats, market-close-cleanup)를 {stock_code} 앞에 선언해야
#   FastAPI가 파라미터 라우트보다 먼저 매칭한다.

@app.get("/api/realtime-candles/stats")
async def get_realtime_candle_stats():
    """실시간 3분봉 집계 현황 (구독 종목 수, 봉 수 등)."""
    from managers.realtime_candle_manager import realtime_candle_manager
    return realtime_candle_manager.get_stats()


@app.post("/api/realtime-candles/market-close-cleanup")
async def realtime_candle_market_close_cleanup():
    """장 종료 후 실시간 체결 구독 전체 해제 + 봉 히스토리 초기화."""
    from managers.realtime_candle_manager import realtime_candle_manager
    stats_before = realtime_candle_manager.get_stats()
    await realtime_candle_manager.on_market_close(log_prefix="[배치 장종료 정리]")
    logger.info("🧹 [API] /api/realtime-candles/market-close-cleanup 호출됨")
    return {
        "message": "실시간 구독 해제 및 봉 히스토리 초기화 완료",
        "before": stats_before,
        "after": realtime_candle_manager.get_stats(),
    }


@app.post("/api/realtime-candles/resubscribe-universe")
async def realtime_candle_resubscribe_universe():
    """MA1592 장부편입 종목 + HOLDING 포지션 실시간 구독 누락분 보정.

    서버 재시작 없이 Ma1592UniverseStore 장부와 PendingBuySignal을
    다시 읽어 미구독 종목을 즉시 구독한다.
    """
    from managers.realtime_candle_manager import realtime_candle_manager
    stats_before = realtime_candle_manager.get_stats()

    # HOLDING
    holding_codes = realtime_candle_manager._get_holding_codes()
    # PendingBuySignal + Ma1592Universe
    pending_codes = realtime_candle_manager._get_pending_signal_codes()

    all_codes = list(dict.fromkeys(holding_codes + pending_codes))
    newly_subscribed = []
    for code in all_codes:
        if not realtime_candle_manager.is_subscribed(code):
            ok = await realtime_candle_manager.subscribe(code)
            if ok:
                newly_subscribed.append(code)

    logger.info(
        f"📡 [API] resubscribe-universe — 대상 {len(all_codes)}종목, "
        f"신규구독 {len(newly_subscribed)}종목: {newly_subscribed}"
    )
    return {
        "message": "장부편입 + HOLDING 누락 구독 보정 완료",
        "target_codes": all_codes,
        "newly_subscribed": newly_subscribed,
        "before": stats_before,
        "after": realtime_candle_manager.get_stats(),
    }


@app.get("/api/realtime-candles/{stock_code}")
async def get_realtime_candles(stock_code: str, count: int = 20, period_min: int = 3):
    """
    WebSocket 실시간 체결 데이터로 집계된 N분봉 조회.
    REST API(ka10080) 없이 실시간 스트림에서 직접 생성 → API 제한 없음.

    - stock_code: 종목코드 (예: 005930)
    - count: 반환할 최근 봉 수 (기본 20)
    - period_min: 분봉 단위 (기본 3, 변경하면 서버 재시작 필요)
    """
    from managers.realtime_candle_manager import realtime_candle_manager
    code = stock_code.strip().lstrip("A")

    # 구독 중이 아니면 자동 구독 시작
    if not realtime_candle_manager.is_subscribed(code):
        await realtime_candle_manager.subscribe(code)
        return {
            "stock_code": code,
            "bars": [],
            "subscribed": True,
            "message": "실시간 구독을 시작했습니다. 잠시 후 데이터가 쌓입니다.",
        }

    bars = realtime_candle_manager.get_candles(code, count=count, include_current=True)
    return {
        "stock_code": code,
        "period_min": realtime_candle_manager.period_min,
        "bars": bars,
        "count": len(bars),
        "subscribed": True,
    }


@app.post("/api/realtime-candles/subscribe/{stock_code}")
async def subscribe_realtime_candle(stock_code: str):
    """종목 실시간 체결 구독 시작 (3분봉 집계용)."""
    from managers.realtime_candle_manager import realtime_candle_manager
    code = stock_code.strip().lstrip("A")
    ok = await realtime_candle_manager.subscribe(code)
    return {"stock_code": code, "subscribed": ok}


@app.delete("/api/realtime-candles/subscribe/{stock_code}")
async def unsubscribe_realtime_candle(stock_code: str):
    """종목 실시간 체결 구독 해제."""
    from managers.realtime_candle_manager import realtime_candle_manager
    code = stock_code.strip().lstrip("A")
    ok = await realtime_candle_manager.unsubscribe(code)
    return {"stock_code": code, "unsubscribed": ok}


# ===== 디버그 모드 제어 API =====

@app.post("/debug/enable")
async def enable_debugging():
    """디버그 모드 활성화 - 함수 호출 추적 시작"""
    try:
        enable_debug_mode()
        debug_tracer.reset_statistics()
        return {
            "message": "디버그 모드가 활성화되었습니다",
            "debug_enabled": True,
            "description": "이제 모든 함수 호출이 상세하게 로깅됩니다"
        }
    except Exception as e:
        logger.error(f"디버그 모드 활성화 오류: {e}")
        raise HTTPException(status_code=500, detail=f"디버그 모드 활성화 실패: {str(e)}")

@app.post("/debug/disable")
async def disable_debugging():
    """디버그 모드 비활성화 - 함수 호출 추적 중지"""
    try:
        # 통계 출력
        debug_tracer.print_statistics()
        
        disable_debug_mode()
        return {
            "message": "디버그 모드가 비활성화되었습니다",
            "debug_enabled": False,
            "description": "로그 레벨이 INFO로 변경되었습니다"
        }
    except Exception as e:
        logger.error(f"디버그 모드 비활성화 오류: {e}")
        raise HTTPException(status_code=500, detail=f"디버그 모드 비활성화 실패: {str(e)}")

@app.get("/debug/status")
async def get_debug_status():
    """디버그 모드 상태 확인"""
    return {
        "debug_enabled": is_debug_enabled(),
        "call_count": len(debug_tracer.call_count),
        "tracked_functions": list(debug_tracer.call_count.keys()),
        "execution_times": {
            func: {
                "avg": sum(times) / len(times),
                "total": sum(times),
                "count": len(times)
            }
            for func, times in debug_tracer.execution_times.items()
        }
    }

@app.post("/debug/statistics")
async def print_debug_statistics():
    """디버그 통계 출력"""
    try:
        debug_tracer.print_statistics()
        return {
            "message": "디버그 통계가 로그에 출력되었습니다",
            "call_count": debug_tracer.call_count,
            "total_functions": len(debug_tracer.call_count)
        }
    except Exception as e:
        logger.error(f"디버그 통계 출력 오류: {e}")
        raise HTTPException(status_code=500, detail=f"디버그 통계 출력 실패: {str(e)}")

@app.get("/monitoring/status")
async def get_monitoring_status():
    """모니터링 상태 조회 (개선된 상태 정보 포함)"""
    logger.info("🌐 [API] /monitoring/status 엔드포인트 호출됨")
    try:
        # 기본 모니터링 상태
        monitoring_status = await condition_monitor.get_monitoring_status()
        
        # 신호 통계
        signal_stats = await signal_manager.get_signal_statistics()
        
        # API 제한 상태
        api_status = api_rate_limiter.get_status_info()
        
        # 매수 주문 실행기 상태
        buy_executor_status = buy_order_executor.get_status()

        # 자동매매 스캐너 상태
        scanner_status = auto_trade_scanner.get_status()

        settings_row = None
        for db in get_db():
            settings_row = get_auto_trade_settings_row(db)
            break
        session_window = (
            linked_trading_session_window_str(settings_row) if settings_row else None
        )
        
        # 통합 상태 정보
        status = {
            "monitoring": monitoring_status,
            "auto_trade_scanner": scanner_status,
            "signals": signal_stats,
            "api_limiter": api_status,
            "buy_executor": buy_executor_status,
            "linked_session_window": session_window,
            "stop_loss_session_window": stop_loss_monitoring_window_str(),
            "trade_start_time": settings_row.trade_start_time if settings_row else None,
            "trade_end_time": settings_row.trade_end_time if settings_row else None,
            "in_linked_session": in_linked_trading_session(settings_row) if settings_row else False,
            "in_stop_loss_session": is_stop_loss_monitoring_session(settings_row),
            "timestamp": kst_now_iso()
        }
        
        logger.info(f"🌐 [API] 모니터링 상태 조회 성공")
        return status
    except Exception as e:
        logger.error(f"🌐 [API] 모니터링 상태 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="모니터링 상태 조회 중 오류가 발생했습니다.")

@app.get("/chart/image/{stock_code}")
async def get_chart_image(stock_code: str, period: str = "1M"):
    try:
        # 1. 키움 API에서 데이터 가져오기
        chart_data = await kiwoom_api.get_stock_chart_data(stock_code, "1D")
        
        if not chart_data:
            raise HTTPException(status_code=404, detail="차트 데이터가 없습니다")
        
        # 2. DataFrame으로 변환 (chart_data는 이미 리스트)
        df = pd.DataFrame(chart_data)
        
        # 3. 날짜 컬럼을 인덱스로 설정
        df['timestamp'] = pd.to_datetime(df['timestamp'])
        df.set_index('timestamp', inplace=True)
        
        # 3-1. 기간에 따른 데이터 필터링
        df = df.sort_index()
        if period == "1Y":
            df = df.tail(250)  # 1년치 데이터 (약 250 거래일)
        elif period == "1M":
            df = df.tail(30)   # 1개월치 데이터
        elif period == "1W":
            df = df.tail(7)    # 1주치 데이터
        else:
            df = df.tail(500)  # 기본값 (약 2년치)
        
        # 4. mplfinance에 필요한 컬럼명으로 변경
        df = df.rename(columns={
            'open': 'Open',
            'high': 'High', 
            'low': 'Low',
            'close': 'Close',
            'volume': 'Volume'
        })
        
        # 4-1. 일목균형표 데이터 생성 (경고 억제)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            id_ichimoku = IchimokuIndicator(high=df['High'], low=df['Low'], visual=True, fillna=True)
            df['span_a'] = id_ichimoku.ichimoku_a()
            df['span_b'] = id_ichimoku.ichimoku_b()
            df['base_line'] = id_ichimoku.ichimoku_base_line()
            df['conv_line'] = id_ichimoku.ichimoku_conversion_line()
        
        # 5. 색상 설정
        mc = mpf.make_marketcolors(
            up="red",
            down="blue",
            volume="inherit"
        )
        
        # 6. 일목균형표 그래프 추가
        added_plots = [
            mpf.make_addplot(df['span_a'], color='orange', alpha=0.7, width=1.5),
            mpf.make_addplot(df['span_b'], color='purple', alpha=0.7, width=1.5),
            mpf.make_addplot(df['base_line'], color='green', alpha=0.8, width=2),
            mpf.make_addplot(df['conv_line'], color='red', alpha=0.8, width=2)
        ]
        
        # 7. 스타일 설정
        s = mpf.make_mpf_style(
            base_mpf_style="charles",
            marketcolors=mc,
            gridaxis='both',
            y_on_right=True,
            facecolor='white',
            edgecolor='black'
        )
        
        # 8. 차트 생성 (메모리에 저장)
        buf = io.BytesIO()
        fig, axes = mpf.plot(
            data=df,
            type='candle',
            style=s,
            figratio=(18, 10),  # 차트 크기 증가
            mav=(20, 60),  # 이동평균 20일선, 60일선으로 변경
            volume=True,
            scale_width_adjustment=dict(volume=0.6, candle=1.2),
            addplot=added_plots,
            savefig=dict(fname=buf, format='png', dpi=200, bbox_inches='tight'),  # DPI 증가
            returnfig=True,
            tight_layout=True
        )
        
        # 8-1. 범례 추가 (수정된 버전)
        if fig and axes and len(axes) > 0:
            try:
                # 메인 차트에 범례 추가 - mlines.Line2D 사용
                legend_elements = [
                    mlines.Line2D([0], [0], color='orange', lw=2, alpha=0.7, label='선행스팬A'),
                    mlines.Line2D([0], [0], color='purple', lw=2, alpha=0.7, label='선행스팬B'),
                    mlines.Line2D([0], [0], color='green', lw=2, alpha=0.8, label='기준선'),
                    mlines.Line2D([0], [0], color='red', lw=2, alpha=0.8, label='전환선'),
                    mlines.Line2D([0], [0], color='blue', lw=1, label='20일 이평선'),
                    mlines.Line2D([0], [0], color='orange', lw=1, label='60일 이평선')
                ]
                
                axes[0].legend(
                    handles=legend_elements,
                    loc='upper left',
                    fontsize=10,
                    frameon=True,
                    fancybox=True,
                    shadow=True,
                    ncol=3,
                    bbox_to_anchor=(0, 1)
                )
            except Exception as legend_error:
                logger.warning(f"Legend 설정 오류: {legend_error}")
        
        buf.seek(0)
        
        # 9. 이미지를 base64로 인코딩
        img_base64 = base64.b64encode(buf.getvalue()).decode('utf-8')
        buf.close()
        
        # matplotlib figure 메모리 정리
        if fig:
            plt.close(fig)
        
        return {"image": f"data:image/png;base64,{img_base64}"}
        
    except Exception as e:
        logger.error(f"차트 생성 오류: {e}")
        raise HTTPException(status_code=500, detail=f"차트 생성 실패: {str(e)}")

@app.get("/stocks/{stock_code}/news")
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

@app.get("/stocks/{stock_code}/discussions")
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

@app.get("/stocks/{stock_code}/info")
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

@app.get("/stocks/{stock_code}/snapshot")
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

@app.get("/stocks/{stock_code}/investor-history")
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

@app.get("/api/widget-summary")
async def get_widget_summary(
    authorization: Optional[str] = Header(default=None),
):
    """iOS 위젯 전용 읽기 전용 요약."""
    configured = Config.STOCKE_WIDGET_TOKEN.strip()
    if not configured:
        raise HTTPException(status_code=503, detail="위젯 토큰이 설정되지 않았습니다")

    scheme, _, supplied = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not supplied or not hmac.compare_digest(supplied.strip(), configured):
        raise HTTPException(status_code=401, detail="인증에 실패했습니다")

    positions = []
    settings = None
    for db in get_db():
        session = db
        settings = get_auto_trade_settings_row(session)
        positions = (
            session.query(Position)
            .filter(Position.status == "HOLDING")
            .order_by(Position.buy_time.desc())
            .limit(100)
            .all()
        )
        break

    unrealized_pnl = sum(int(p.current_profit_loss or 0) for p in positions)
    eval_amount = sum(
        int(p.current_price or p.buy_price or 0) * int(p.buy_quantity or 0)
        for p in positions
    )
    buy_amount = sum(
        int(p.actual_buy_amount or p.buy_amount or p.buy_price * p.buy_quantity or 0)
        for p in positions
    )
    pnl_rate = (unrealized_pnl / buy_amount * 100) if buy_amount else 0.0

    running = bool(settings and settings.is_enabled)
    recent_events = merge_activity_events(activity_log.get_recent(20), 20)
    recent_message = ""
    if recent_events:
        recent_message = str(recent_events[0].get("message") or "")

    daily_williams_signals = []
    try:
        from utils.condition_code_sets import DAILY_WILLIAMS
        from utils.fundamental_mart_store import list_latest

        daily_williams = await DAILY_WILLIAMS.get_codes()
        codes = sorted(daily_williams.get("codes") or [])
        if codes:
            result = list_latest(
                limit=10,
                offset=0,
                sort_by="market_cap",
                sort_desc=True,
                stock_codes=codes,
            )
            daily_williams_signals = [
                {
                    "stock_code": str(item.get("stock_code") or "").zfill(6),
                    "stock_name": str(item.get("stock_name") or ""),
                }
                for item in (result.get("items") or [])
                if item.get("stock_code")
            ][:10]
    except Exception as e:
        logger.warning("위젯 일봉윌리암 종목 조회 실패: %s", e)

    return {
        "position_count": len(positions),
        "evaluation_amount": eval_amount,
        "buy_amount": buy_amount,
        "unrealized_pnl": unrealized_pnl,
        "unrealized_pnl_rate": round(pnl_rate, 2),
        "auto_trade_enabled": running,
        "mock_mode": Config.KIWOOM_USE_MOCK_ACCOUNT,
        "recent_message": recent_message,
        "daily_williams_signals": daily_williams_signals,
        "timestamp": kst_now_iso(),
    }

@app.get("/api/status")
async def get_status():
    logger.info("🔄 [DEBUG] API 상태 체크 요청")
    logger.info(f"🔄 [DEBUG] kiwoom_api.running: {kiwoom_api.running}")
    logger.info(f"🔄 [DEBUG] kiwoom_api.websocket: {kiwoom_api.websocket}")
    logger.info(f"🔄 [DEBUG] kiwoom_api.websocket is not None: {kiwoom_api.websocket is not None}")
    
    use_mock = Config.KIWOOM_USE_MOCK_ACCOUNT
    return {
        "running": kiwoom_api.running,
        "websocket_connected": kiwoom_api.websocket is not None,
        "token_valid": kiwoom_api.token_manager.is_token_valid(),
        "api_rate_limit": api_rate_limiter.get_status_info(),
        "mock_mode": use_mock,
        "account_type": "모의투자" if use_mock else "실계좌",
        "real_site_url": Config.REAL_SITE_URL,
        "mock_site_url": Config.MOCK_SITE_URL,
    }

@app.get("/api/rate-limit-status")
async def get_rate_limit_status():
    """API 제한 상태 상세 조회"""
    try:
        status_info = api_rate_limiter.get_status_info()
        
        # 로그에도 현재 상태 출력
        api_rate_limiter.log_current_status()
        
        return JSONResponse(content=status_info, media_type="application/json; charset=utf-8")
        
    except Exception as e:
        logger.error(f"API 제한 상태 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="API 제한 상태 조회 중 오류가 발생했습니다.")

@app.get("/account/balance")
async def get_account_balance():
    """계좌 잔고 정보 조회 - 키움 API kt00004 스펙 기반"""
    try:
        now = time.monotonic()
        cached = _balance_cache.get("data")
        cache_age = now - _balance_cache.get("at", 0)
        if cached and cache_age < BALANCE_CACHE_SEC:
            return cached

        from utils.api_traffic_guard import should_defer_dashboard_live
        if should_defer_dashboard_live() and cached:
            return cached

        # 모의투자 계좌 사용 여부 확인
        use_mock_account = config.KIWOOM_USE_MOCK_ACCOUNT
        account_number = config.KIWOOM_MOCK_ACCOUNT_NUMBER if use_mock_account else config.KIWOOM_ACCOUNT_NUMBER
        account_type = "모의투자" if use_mock_account else "실계좌"
        
        logger.info(f"🌐 [API] 계좌 설정 - 타입: {account_type}, 번호: {account_number}")
        logger.info(f"🌐 [API] 계좌 정보 조회 - {account_type} 계좌: {account_number}")
        
        token_valid = bool(kiwoom_api.token_manager.get_valid_token())
        logger.info(f"🌐 [API] REST API 토큰 유효성: {token_valid}")
        
        if not token_valid:
            if _is_usable_balance_cache(cached) and cache_age < BALANCE_STALE_MAX_SEC:
                return _return_stale_balance(cached, "토큰 만료")
            logger.info("🌐 [API] 키움 API 토큰이 유효하지 않습니다.")
            balance_data = _empty_balance_error(account_number, account_type, "토큰 없음")
        else:
            logger.info(f"🌐 [API] 키움 REST API에서 {account_type} 계좌 정보 조회 중...")
            try:
                balance_data = await asyncio.wait_for(
                    kiwoom_api.get_account_balance(account_number),
                    timeout=15.0,
                )
            except asyncio.TimeoutError:
                if _is_usable_balance_cache(cached) and cache_age < BALANCE_STALE_MAX_SEC:
                    return _return_stale_balance(cached, "조회 타임아웃")
                logger.warning("🌐 [API] 키움 계좌 조회 타임아웃 (15초)")
                balance_data = _empty_balance_error(account_number, account_type, "타임아웃")
            
            if balance_data and balance_data.get("_cached"):
                balance_data.setdefault("_data_source", "CACHE")
                balance_data["_api_connected"] = True
                balance_data["_token_valid"] = True
                balance_data["_account_type"] = account_type
                balance_data["acnt_no"] = account_number
                logger.debug(f"🌐 [API] {account_type} 계좌 정보 — 캐시 데이터 사용")
            elif not balance_data or balance_data.get("_error"):
                err = (balance_data or {}).get("_error_msg") or (balance_data or {}).get("_error") or "키움 API 응답 없음"
                if _is_usable_balance_cache(cached) and cache_age < BALANCE_STALE_MAX_SEC:
                    return _return_stale_balance(cached, err)
                logger.warning(f"🌐 [API] 계좌 조회 실패 — {err}")
                balance_data = _empty_balance_error(account_number, account_type, err)
            else:
                balance_data["_data_source"] = "REAL_API"
                balance_data["_api_connected"] = True
                balance_data["_token_valid"] = True
                balance_data["_account_type"] = account_type
                balance_data["acnt_no"] = account_number
                logger.info(f"🌐 [API] 키움 REST API {account_type} 계좌 정보 조회 성공")
        
        logger.info(f"{account_type} 계좌 잔고 정보 조회 완료")
        result = enrich_balance_cash_reserve(balance_data)
        if result.get("_api_connected"):
            _balance_cache["at"] = time.monotonic()
            _balance_cache["data"] = result
        return result
        
    except Exception as e:
        logger.error(f"계좌 잔고 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="계좌 잔고 조회 중 오류가 발생했습니다.")

@app.get("/account/overseas")
async def get_account_overseas():
    """해외(미국) 계좌 상세 조회 — ust21070 잔고 + ust21160 예수금. 조회 전용."""
    try:
        use_mock_account = config.KIWOOM_USE_MOCK_ACCOUNT
        account_type = "모의투자" if use_mock_account else "실계좌"
        token_valid = bool(kiwoom_api.token_manager.get_valid_token())
        if not token_valid:
            return {
                "market": "US",
                "market_label": "해외(미국)",
                "holdings": [],
                "deposit": {"usd_deposit": 0.0},
                "summary": {
                    "holding_count": 0,
                    "qty_sum": 0.0,
                    "eval_sum": 0.0,
                    "buy_sum": 0.0,
                    "pl_sum": 0.0,
                    "pl_rate": 0.0,
                    "usd_deposit": 0.0,
                    "currency_hint": "USD",
                },
                "_account_type": account_type,
                "_api_connected": False,
                "_token_valid": False,
                "_data_source": "API_ERROR",
                "_error": "no_token",
                "_error_msg": "토큰 없음",
            }

        result = await asyncio.wait_for(
            kiwoom_api.get_us_account_overview(max_wait=15.0),
            timeout=20.0,
        )
        if not isinstance(result, dict):
            result = {"_error": "bad_response", "_error_msg": "응답 형식 오류"}
        result.setdefault("_account_type", account_type)
        result.setdefault("market", "US")
        result.setdefault("market_label", "해외(미국)")
        return result
    except asyncio.TimeoutError:
        logger.warning("🌐 [API] 해외(미국) 계좌 조회 타임아웃")
        return {
            "market": "US",
            "market_label": "해외(미국)",
            "holdings": [],
            "deposit": {"usd_deposit": 0.0},
            "summary": {
                "holding_count": 0,
                "qty_sum": 0.0,
                "eval_sum": 0.0,
                "buy_sum": 0.0,
                "pl_sum": 0.0,
                "pl_rate": 0.0,
                "usd_deposit": 0.0,
                "currency_hint": "USD",
            },
            "_account_type": "모의투자" if config.KIWOOM_USE_MOCK_ACCOUNT else "실계좌",
            "_api_connected": False,
            "_token_valid": True,
            "_data_source": "API_ERROR",
            "_error": "timeout",
            "_error_msg": "해외 계좌 조회 타임아웃",
        }
    except Exception as e:
        logger.error(f"해외(미국) 계좌 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="해외 계좌 조회 중 오류가 발생했습니다.")


@app.get("/account/holdings")
async def get_account_holdings():
    """보유종목 정보 조회 - 키움 API kt00004 스펙 기반"""
    try:
        # 모의투자 계좌 사용 여부 확인
        use_mock_account = config.KIWOOM_USE_MOCK_ACCOUNT
        account_number = config.KIWOOM_MOCK_ACCOUNT_NUMBER if use_mock_account else config.KIWOOM_ACCOUNT_NUMBER
        account_type = "모의투자" if use_mock_account else "실계좌"
        
        logger.info(f"🌐 [API] 계좌 설정 - 타입: {account_type}, 번호: {account_number}")
        logger.info(f"🌐 [API] 보유종목 조회 - {account_type} 계좌: {account_number}")
        
        # 키움 API 토큰 유효성 확인 (REST API는 WebSocket과 독립적)
        token_valid = bool(kiwoom_api.token_manager.get_valid_token())
        logger.info(f"🌐 [API] REST API 토큰 유효성: {token_valid}")
        
        if not token_valid:
            logger.warning("🌐 [API] 키움 API 토큰이 유효하지 않습니다. 빈 데이터를 반환합니다.")
            # API 연결 실패 시 빈 데이터 반환
            holdings_data = {
                "acnt_no": account_number,
                "acnt_type": account_type,
                "stk_acnt_evlt_prst": [],
                "_data_source": "API_ERROR",
                "_api_connected": False,
                "_token_valid": False,
                "_account_type": account_type
            }
        else:
            # 실제 키움 API에서 보유종목 조회 (모의투자 계좌 사용)
            logger.info(f"🌐 [API] 키움 REST API에서 {account_type} 보유종목 조회 중...")
            balance_data = await kiwoom_api.get_account_balance(account_number)
            
            if balance_data and 'stk_acnt_evlt_prst' in balance_data:
                holdings_data = {
                    "acnt_no": account_number,
                    "acnt_type": account_type,
                    "stk_acnt_evlt_prst": balance_data['stk_acnt_evlt_prst']
                }
                logger.info(f"🌐 [API] 실제 {account_type} 보유종목 {len(holdings_data['stk_acnt_evlt_prst'])}건 조회 성공")
            else:
                logger.warning("🌐 [API] 보유종목 데이터가 없습니다. 빈 목록을 반환합니다.")
                holdings_data = {
                    "acnt_no": account_number,
                    "acnt_type": account_type,
                    "stk_acnt_evlt_prst": []
                }
        
        logger.info(f"{account_type} 보유종목 {len(holdings_data['stk_acnt_evlt_prst'])}건 조회 완료")
        return holdings_data
        
    except Exception as e:
        logger.error(f"보유종목 조회 오류: {e}")
        return {
            "error": str(e),
            "acnt_no": config.KIWOOM_MOCK_ACCOUNT_NUMBER if config.KIWOOM_USE_MOCK_ACCOUNT else config.KIWOOM_ACCOUNT_NUMBER,
            "acnt_type": "모의투자" if config.KIWOOM_USE_MOCK_ACCOUNT else "실계좌",
            "stk_acnt_evlt_prst": []
        }
@app.get("/account/profit")
async def get_account_profit(limit: int = 200, stex_tp: str = "0"):
    """보유종목 수익현황(ka10085)"""
    try:
        token_valid = bool(kiwoom_api.token_manager.get_valid_token())
        logger.info(f"🌐 [API] REST API 토큰 유효성: {token_valid}")

        if not token_valid:
            logger.warning("🌐 [API] 토큰 없음 - 빈 데이터 반환")
            return {
                "positions": [],
                "_data_source": "API_ERROR",
                "_api_connected": False,
                "_token_valid": False
            }

        result = await kiwoom_api.get_account_profit(stex_tp=stex_tp, limit=limit)
        logger.info(f"보유종목 수익현황 {len(result.get('positions', []))}건")
        return result

    except Exception as e:
        logger.error(f"보유종목 수익현황 조회 오류: {e}")
        return {"positions": [], "_data_source": "API_ERROR"}

# 매수 주문 관련 API
class BuyOrderRequest(BaseModel):
    stock_code: str
    quantity: int
    price: int = 0  # 0이면 시장가
    order_type: str = "3"  # "3": 시장가, "0": 지정가(보통)  (키움 kt10000 기준)

@app.post("/trading/buy")
async def place_buy_order(req: BuyOrderRequest):
    """주식 매수 주문"""
    try:
        logger.info(f"매수 주문 요청: {req.stock_code}, 수량: {req.quantity}, 가격: {req.price}")

        # UI에서 들어오는 코드(01/00) 호환: 01(시장가)->3, 00(지정가)->0
        mapped_order_type = req.order_type
        if mapped_order_type in ("01", "market", "MARKET"):
            mapped_order_type = "3"
        elif mapped_order_type in ("00", "limit", "LIMIT"):
            mapped_order_type = "0"

        from utils.market_hours import is_krx_session
        stex = "KRX"
        price = int(req.price or 0)
        if not is_krx_session():
            stex = "SOR"
            if mapped_order_type == "3":
                mapped_order_type = "0"
            if price <= 0:
                live_px = await kiwoom_api.get_current_price(
                    req.stock_code, allow_off_hours=True,
                )
                if not live_px:
                    return {
                        "success": False,
                        "message": "NXT/연장 매수: 현재가를 조회할 수 없습니다",
                        "stock_code": req.stock_code,
                    }
                price = int(live_px)

        result = await kiwoom_api.place_buy_order(
            stock_code=req.stock_code,
            quantity=req.quantity,
            price=price,
            order_type=mapped_order_type,
            dmst_stex_tp=stex,
        )
        
        if result.get("success"):
            logger.info(f"매수 주문 성공: {req.stock_code}")
            return {
                "success": True,
                "message": "매수 주문이 성공적으로 접수되었습니다.",
                "order_id": result.get("order_id", ""),
                "stock_code": req.stock_code,
                "quantity": req.quantity,
                "price": req.price
            }
        else:
            logger.error(f"매수 주문 실패: {req.stock_code} - {result.get('error')}")
            return {
                "success": False,
                "message": f"매수 주문 실패: {result.get('error')}",
                "stock_code": req.stock_code
            }
            
    except Exception as e:
        logger.error(f"매수 주문 API 오류: {e}")
        raise HTTPException(status_code=500, detail="매수 주문 중 오류가 발생했습니다.")

@app.get("/trading/orders")
async def get_order_history(limit: int = 100):
    """매수 주문·체결 내역 (ORDERED·FILLED·FAILED).

    같은 시그널에 여러 체결(1·2·3차 등)이 있으면 체결 건별로 분리해 반환한다.
    """
    try:
        orders = []
        for db in get_db():
            session: Session = db
            cap = min(max(limit, 1), 200)
            rows = (
                session.query(PendingBuySignal)
                .filter(
                    PendingBuySignal.status.in_(["ORDERED", "FAILED", "FILLED", "COMPLETED"])
                )
                .order_by(PendingBuySignal.detected_at.desc())
                .limit(cap)
                .all()
            )
            signal_ids = [r.id for r in rows]
            fills_by_signal: Dict[int, List[PositionBuyFill]] = {}
            if signal_ids:
                for fill in (
                    session.query(PositionBuyFill)
                    .filter(PositionBuyFill.signal_id.in_(signal_ids))
                    .order_by(PositionBuyFill.filled_at.asc())
                    .all()
                ):
                    fills_by_signal.setdefault(fill.signal_id, []).append(fill)

            from utils.auto_trade_engine import parse_signal_meta
            from utils.stock_exit_replay import STRATEGY_LABELS, _normalize_strategy

            def _strategy_fields(meta: Dict) -> tuple:
                raw_strategy = meta.get("strategy") or meta.get("strategy_key")
                strategy_key = _normalize_strategy(raw_strategy) if raw_strategy else None
                if not raw_strategy and meta.get("gate_pack"):
                    strategy_key = _normalize_strategy(str(meta.get("gate_pack")))
                return strategy_key, (
                    STRATEGY_LABELS.get(strategy_key) if strategy_key else None
                )

            def _entry_leg_from(meta: Dict, fill: Optional[PositionBuyFill] = None) -> Optional[int]:
                note = (fill.note if fill else None) or ""
                for token in ("종가배팅", "역매공파", "15/92홀드", "MA1592"):
                    if token in note:
                        try:
                            # "종가배팅 2차" / "15/90홀드 3차"
                            part = note.split(token, 1)[1].strip()
                            return int("".join(ch for ch in part if ch.isdigit()) or 0) or None
                        except (TypeError, ValueError):
                            pass
                for key in ("entry_leg", "jongga_entry_leg", "ymgp_entry_leg", "ma1592_entry_leg"):
                    try:
                        v = int(meta.get(key) or 0)
                        if v > 0:
                            return v
                    except (TypeError, ValueError):
                        continue
                if fill and str(fill.fill_type or "").upper() == "ADD":
                    return 2
                if fill and str(fill.fill_type or "").upper() == "INITIAL":
                    return 1
                return None

            for row in rows:
                fill_rows = fills_by_signal.get(row.id) or []
                meta = parse_signal_meta(row)
                strategy_key, strategy_label = _strategy_fields(meta)

                # 체결 이력이 있으면 건별로 분리 (1·2·3차 등)
                if fill_rows and row.status in ("FILLED", "COMPLETED"):
                    for idx, fill in enumerate(fill_rows, start=1):
                        entry_leg = _entry_leg_from(meta, fill) or idx
                        fill_type = str(fill.fill_type or "").upper() or None
                        # 체결 시 저장된 note가 있으면 유지 (추가매수로 신호 meta가 덮여도 차수 보존)
                        fill_note = fill.note
                        if not fill_note:
                            if strategy_key == "jongga":
                                fill_note = f"종가배팅 {entry_leg}차"
                            elif strategy_key == "ymgp":
                                fill_note = f"역매공파 {entry_leg}차"
                            elif strategy_key == "ma1592":
                                fill_note = f"15/92홀드 {entry_leg}차"
                        orders.append(
                            {
                                "id": f"{row.id}-{fill.id}",
                                "signal_id": row.id,
                                "fill_id": fill.id,
                                "stock_code": row.stock_code,
                                "stock_name": row.stock_name,
                                "status": row.status,
                                "detected_at": utc_naive_to_api_iso(row.detected_at),
                                "filled_at": utc_naive_to_api_iso(fill.filled_at),
                                "fill_price": int(fill.price) if fill.price is not None else None,
                                "fill_quantity": int(fill.quantity) if fill.quantity is not None else None,
                                "fill_amount": int(fill.amount) if fill.amount is not None else None,
                                "fill_type": fill_type,
                                "fill_note": fill_note,
                                "entry_leg": entry_leg,
                                "condition_id": row.condition_id,
                                "failure_reason": getattr(row, "failure_reason", None),
                                "strategy_key": strategy_key,
                                "strategy_label": strategy_label,
                            }
                        )
                    continue

                initial = next(
                    (f for f in fill_rows if f.fill_type == "INITIAL"),
                    fill_rows[0] if fill_rows else None,
                )
                fill_qty = sum(int(f.quantity or 0) for f in fill_rows) if fill_rows else None
                fill_amt = sum(int(f.amount or 0) for f in fill_rows) if fill_rows else None
                orders.append(
                    {
                        "id": row.id,
                        "signal_id": row.id,
                        "stock_code": row.stock_code,
                        "stock_name": row.stock_name,
                        "status": row.status,
                        "detected_at": utc_naive_to_api_iso(row.detected_at),
                        "filled_at": utc_naive_to_api_iso(initial.filled_at) if initial else None,
                        "fill_price": int(initial.price) if initial else None,
                        "fill_quantity": fill_qty,
                        "fill_amount": fill_amt,
                        "fill_type": (initial.fill_type if initial else None),
                        "fill_note": (initial.note if initial else None),
                        "entry_leg": _entry_leg_from(meta, initial),
                        "condition_id": row.condition_id,
                        "failure_reason": getattr(row, "failure_reason", None),
                        "strategy_key": strategy_key,
                        "strategy_label": strategy_label,
                    }
                )

            # 최신 체결 시각 기준으로 정렬·상한
            def _sort_key(o: Dict) -> str:
                return str(o.get("filled_at") or o.get("detected_at") or "")

            orders.sort(key=_sort_key, reverse=True)
            orders = orders[:cap]
            break

        return {
            "orders": orders,
            "total": len(orders)
        }
        
    except Exception as e:
        logger.error(f"주문 내역 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="주문 내역 조회 중 오류가 발생했습니다.")

# 개선된 시스템 관련 API 엔드포인트들
@app.get("/api/rate-limiter/status")
async def get_api_rate_limiter_status():
    """API 제한 상태 조회"""
    try:
        status = api_rate_limiter.get_status_info()
        return status
    except Exception as e:
        logger.error(f"API 제한 상태 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="API 제한 상태 조회 중 오류가 발생했습니다.")

@app.post("/api/rate-limiter/reset")
async def reset_api_rate_limiter():
    """API 제한 상태 수동 리셋"""
    try:
        api_rate_limiter.reset_limits()
        return {"message": "API 제한 상태가 리셋되었습니다."}
    except Exception as e:
        logger.error(f"API 제한 상태 리셋 오류: {e}")
        raise HTTPException(status_code=500, detail="API 제한 상태 리셋 중 오류가 발생했습니다.")

@app.get("/signals/statistics")
async def get_signal_statistics():
    """신호 통계 조회"""
    try:
        stats = await signal_manager.get_signal_statistics()
        return stats
    except Exception as e:
        logger.error(f"신호 통계 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="신호 통계 조회 중 오류가 발생했습니다.")

@app.post("/signals/cleanup")
async def cleanup_old_signals(days: int = 7):
    """오래된 신호 정리"""
    try:
        deleted_count = await signal_manager.cleanup_old_signals(days)
        return {
            "message": f"오래된 신호 {deleted_count}개가 정리되었습니다.",
            "deleted_count": deleted_count
        }
    except Exception as e:
        logger.error(f"신호 정리 오류: {e}")
        raise HTTPException(status_code=500, detail="신호 정리 중 오류가 발생했습니다.")

@app.post("/signals/cleanup-failed")
async def cleanup_failed_signals():
    """실패한 신호 일괄 정리"""
    try:
        deleted_count = 0
        for db in get_db():
            session: Session = db
            # FAILED 상태인 Signal 조회
            failed_signals = session.query(PendingBuySignal).filter(
                PendingBuySignal.status == "FAILED"
            ).all()
            
            # 관련 Position이 없는 Signal만 삭제
            for signal in failed_signals:
                position = session.query(Position).filter(Position.signal_id == signal.id).first()
                if not position:  # Position이 없으면 삭제
                    session.delete(signal)
                    deleted_count += 1
            
            session.commit()
            break
        
        logger.info(f"🗑️ [API] 실패한 신호 {deleted_count}개 정리 완료")
        return {
            "message": f"실패한 신호 {deleted_count}개가 정리되었습니다.",
            "deleted_count": deleted_count
        }
    except Exception as e:
        logger.error(f"실패 신호 정리 오류: {e}")
        raise HTTPException(status_code=500, detail="실패 신호 정리 중 오류가 발생했습니다.")

@app.get("/buy-executor/status")
async def get_buy_executor_status():
    """매수 주문 실행기 상태 조회"""
    try:
        status = {
            "is_running": buy_order_executor.is_running,
            "auto_trade_settings_loaded": buy_order_executor.auto_trade_settings is not None,
            "auto_trade_enabled": buy_order_executor.auto_trade_settings.is_enabled if buy_order_executor.auto_trade_settings else False,
            "max_invest_amount": buy_order_executor.auto_trade_settings.max_invest_amount if buy_order_executor.auto_trade_settings else 0,
            "max_retry_attempts": buy_order_executor.max_retry_attempts,
            "retry_delay_seconds": buy_order_executor.retry_delay_seconds
        }
        return status
    except Exception as e:
        logger.error(f"매수 주문 실행기 상태 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="매수 주문 실행기 상태 조회 중 오류가 발생했습니다.")

@app.post("/buy-executor/start")
async def start_buy_executor():
    """매수 주문 실행기 시작"""
    try:
        if not buy_order_executor.is_running:
            asyncio.create_task(buy_order_executor.start_processing())
            return {"message": "매수 주문 실행기가 시작되었습니다."}
        else:
            return {"message": "매수 주문 실행기가 이미 실행 중입니다."}
    except Exception as e:
        logger.error(f"매수 주문 실행기 시작 오류: {e}")
        raise HTTPException(status_code=500, detail="매수 주문 실행기 시작 중 오류가 발생했습니다.")

@app.post("/buy-executor/stop")
async def stop_buy_executor():
    """매수 주문 실행기 중지"""
    try:
        await buy_order_executor.stop_processing()
        return {"message": "매수 주문 실행기가 중지되었습니다."}
    except Exception as e:
        logger.error(f"매수 주문 실행기 중지 오류: {e}")
        raise HTTPException(status_code=500, detail="매수 주문 실행기 중지 중 오류가 발생했습니다.")

# ===== 관심종목 관리 API =====

@app.get("/watchlist/")
async def get_watchlist():
    """관심종목 목록 조회 (수기등록과 조건식 종목 구분)"""
    try:
        for db in get_db():
            session: Session = db
            watchlist = session.query(WatchlistStock).order_by(WatchlistStock.added_at.desc()).all()
            
            result = []
            for stock in watchlist:
                result.append({
                    "id": stock.id,
                    "stock_code": stock.stock_code,
                    "stock_name": stock.stock_name,
                    "added_at": stock.added_at.isoformat(),
                    "is_active": stock.is_active,
                    "notes": stock.notes,
                    "source_type": stock.source_type,
                    "condition_id": stock.condition_id,
                    "condition_name": stock.condition_name,
                    "last_condition_check": stock.last_condition_check.isoformat() if stock.last_condition_check else None,
                    "condition_status": stock.condition_status
                })
            
            return {"watchlist": result}
    except Exception as e:
        logger.error(f"관심종목 목록 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="관심종목 목록 조회 중 오류가 발생했습니다.")

@app.post("/watchlist/add")
async def add_watchlist_stock(req: WatchlistAddRequest):
    """관심종목 추가"""
    try:
        for db in get_db():
            session: Session = db
            
            # 중복 확인
            existing = session.query(WatchlistStock).filter(
                WatchlistStock.stock_code == req.stock_code
            ).first()
            
            if existing:
                raise HTTPException(status_code=400, detail=f"이미 관심종목에 등록된 종목입니다: {req.stock_code}")
            
            # 새 관심종목 추가 (수기등록으로 표시)
            new_stock = WatchlistStock(
                stock_code=req.stock_code,
                stock_name=req.stock_name,
                notes=req.notes,
                is_active=True,
                source_type="MANUAL"
            )
            
            session.add(new_stock)
            session.commit()
            
            logger.info(f"관심종목 추가 완료: {req.stock_name}({req.stock_code})")
            return {"message": f"관심종목이 추가되었습니다: {req.stock_name}({req.stock_code})"}
            
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"관심종목 추가 오류: {e}")
        raise HTTPException(status_code=500, detail="관심종목 추가 중 오류가 발생했습니다.")

@app.delete("/watchlist/{stock_code}")
async def remove_watchlist_stock(stock_code: str):
    """관심종목 제거"""
    try:
        for db in get_db():
            session: Session = db
            
            stock = session.query(WatchlistStock).filter(
                WatchlistStock.stock_code == stock_code
            ).first()
            
            if not stock:
                raise HTTPException(status_code=404, detail=f"관심종목을 찾을 수 없습니다: {stock_code}")
            
            session.delete(stock)
            session.commit()
            
            logger.info(f"관심종목 제거 완료: {stock.stock_name}({stock_code})")
            return {"message": f"관심종목이 제거되었습니다: {stock.stock_name}({stock_code})"}
            
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"관심종목 제거 오류: {e}")
        raise HTTPException(status_code=500, detail="관심종목 제거 중 오류가 발생했습니다.")

@app.put("/watchlist/{stock_code}/toggle")
async def toggle_watchlist_stock(stock_code: str, req: WatchlistToggleRequest):
    """관심종목 활성화/비활성화"""
    try:
        for db in get_db():
            session: Session = db
            
            stock = session.query(WatchlistStock).filter(
                WatchlistStock.stock_code == stock_code
            ).first()
            
            if not stock:
                raise HTTPException(status_code=404, detail=f"관심종목을 찾을 수 없습니다: {stock_code}")
            
            stock.is_active = req.is_active
            session.commit()
            
            status = "활성화" if req.is_active else "비활성화"
            logger.info(f"관심종목 {status} 완료: {stock.stock_name}({stock_code})")
            return {"message": f"관심종목이 {status}되었습니다: {stock.stock_name}({stock_code})"}
            
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"관심종목 토글 오류: {e}")
        raise HTTPException(status_code=500, detail="관심종목 토글 중 오류가 발생했습니다.")

# ===== 전략 설정 관리 API =====

@app.get("/strategies/")
async def get_strategies():
    """전략 목록 조회"""
    try:
        for db in get_db():
            session: Session = db
            strategies = session.query(TradingStrategy).order_by(TradingStrategy.strategy_type).all()
            
            result = []
            for strategy in strategies:
                result.append({
                    "id": strategy.id,
                    "strategy_name": strategy.strategy_name,
                    "strategy_type": strategy.strategy_type,
                    "is_enabled": strategy.is_enabled,
                    "parameters": strategy.parameters,
                    "updated_at": strategy.updated_at.isoformat()
                })
            
            return {"strategies": result}
    except Exception as e:
        logger.error(f"전략 목록 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="전략 목록 조회 중 오류가 발생했습니다.")

@app.post("/strategies/{strategy_type}/configure")
async def configure_strategy(strategy_type: str, req: StrategyConfigureRequest):
    """전략 파라미터 설정"""
    try:
        valid_types = ["MOMENTUM", "DISPARITY", "BOLLINGER", "RSI", "ICHIMOKU", "CHAIKIN", "MA1592"]
        if strategy_type not in valid_types:
            raise HTTPException(status_code=400, detail=f"유효하지 않은 전략 타입입니다: {strategy_type}")
        
        for db in get_db():
            session: Session = db
            
            strategy = session.query(TradingStrategy).filter(
                TradingStrategy.strategy_type == strategy_type
            ).first()
            
            if not strategy:
                raise HTTPException(status_code=404, detail=f"전략을 찾을 수 없습니다: {strategy_type}")
            
            strategy.parameters = req.parameters
            strategy.updated_at = datetime.utcnow()
            session.commit()
            
            logger.info(f"전략 파라미터 설정 완료: {strategy.strategy_name}")
            return {"message": f"전략 파라미터가 설정되었습니다: {strategy.strategy_name}"}
            
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"전략 파라미터 설정 오류: {e}")
        raise HTTPException(status_code=500, detail="전략 파라미터 설정 중 오류가 발생했습니다.")

@app.put("/strategies/{strategy_id}/toggle")
async def toggle_strategy(strategy_id: int, req: StrategyToggleRequest):
    """전략 활성화/비활성화"""
    try:
        for db in get_db():
            session: Session = db
            
            strategy = session.query(TradingStrategy).filter(
                TradingStrategy.id == strategy_id
            ).first()
            
            if not strategy:
                raise HTTPException(status_code=404, detail=f"전략을 찾을 수 없습니다: {strategy_id}")
            
            strategy.is_enabled = req.is_enabled
            strategy.updated_at = datetime.utcnow()
            session.commit()
            
            status = "활성화" if req.is_enabled else "비활성화"
            logger.info(f"전략 {status} 완료: {strategy.strategy_name}")
            return {"message": f"전략이 {status}되었습니다: {strategy.strategy_name}"}
            
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"전략 토글 오류: {e}")
        raise HTTPException(status_code=500, detail="전략 토글 중 오류가 발생했습니다.")

# ===== 전략 모니터링 관리 API =====

@app.post("/strategy/start")
async def start_strategy_monitoring():
    """전략 모니터링 시작"""
    try:
        await strategy_manager.start_strategy_monitoring()
        return {"message": "전략 모니터링이 시작되었습니다."}
    except Exception as e:
        logger.error(f"전략 모니터링 시작 오류: {e}")
        raise HTTPException(status_code=500, detail="전략 모니터링 시작 중 오류가 발생했습니다.")

@app.post("/strategy/stop")
async def stop_strategy_monitoring():
    """전략 모니터링 중지"""
    try:
        await strategy_manager.stop_strategy_monitoring()
        return {"message": "전략 모니터링이 중지되었습니다."}
    except Exception as e:
        logger.error(f"전략 모니터링 중지 오류: {e}")
        raise HTTPException(status_code=500, detail="전략 모니터링 중지 중 오류가 발생했습니다.")

@app.get("/strategy/status")
async def get_strategy_status():
    """전략 모니터링 상태 조회"""
    try:
        # strategy_manager에서 상태 조회
        status = await strategy_manager.get_monitoring_status()
        return status
    except Exception as e:
        logger.error(f"전략 모니터링 상태 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="전략 모니터링 상태 조회 중 오류가 발생했습니다.")

# ===== 전략 신호 조회 API =====

@app.get("/signals/by-strategy/{strategy_id}")
async def get_strategy_signals(strategy_id: int, limit: int = 50):
    """특정 전략의 신호 조회"""
    try:
        for db in get_db():
            session: Session = db
            
            signals = session.query(StrategySignal).filter(
                StrategySignal.strategy_id == strategy_id
            ).order_by(StrategySignal.detected_at.desc()).limit(limit).all()
            
            result = []
            for signal in signals:
                result.append({
                    "id": signal.id,
                    "stock_code": signal.stock_code,
                    "stock_name": signal.stock_name,
                    "signal_type": signal.signal_type,
                    "signal_value": signal.signal_value,
                    "detected_at": utc_naive_to_api_iso(signal.detected_at),
                    "status": signal.status,
                    "additional_data": signal.additional_data
                })
            
            return {"signals": result}
    except Exception as e:
        logger.error(f"전략 신호 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="전략 신호 조회 중 오류가 발생했습니다.")

# ===== 관심종목 동기화 관리 API =====

@app.post("/watchlist/sync/start")
async def start_watchlist_sync():
    """관심종목 동기화 시작"""
    try:
        await watchlist_sync_manager.start_auto_sync()
        return {"message": "관심종목 동기화가 시작되었습니다."}
    except Exception as e:
        logger.error(f"관심종목 동기화 시작 오류: {e}")
        raise HTTPException(status_code=500, detail="관심종목 동기화 시작 중 오류가 발생했습니다.")

@app.post("/watchlist/sync/stop")
async def stop_watchlist_sync():
    """관심종목 동기화 중지"""
    try:
        await watchlist_sync_manager.stop_auto_sync()
        return {"message": "관심종목 동기화가 중지되었습니다."}
    except Exception as e:
        logger.error(f"관심종목 동기화 중지 오류: {e}")
        raise HTTPException(status_code=500, detail="관심종목 동기화 중지 중 오류가 발생했습니다.")

@app.get("/watchlist/sync/status")
async def get_watchlist_sync_status():
    """관심종목 동기화 상태 조회"""
    try:
        status = await watchlist_sync_manager.get_sync_status()
        return status
    except Exception as e:
        logger.error(f"관심종목 동기화 상태 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="관심종목 동기화 상태 조회 중 오류가 발생했습니다.")

@app.post("/watchlist/sync/manual")
async def manual_watchlist_sync():
    """관심종목 수동 동기화"""
    try:
        await watchlist_sync_manager.sync_all_conditions()
        return {"message": "관심종목 수동 동기화가 완료되었습니다."}
    except Exception as e:
        logger.error(f"관심종목 수동 동기화 오류: {e}")
        raise HTTPException(status_code=500, detail="관심종목 수동 동기화 중 오류가 발생했습니다.")

@app.get("/watchlist/sync/config")
async def get_watchlist_sync_config():
    """관심종목 동기화 설정 조회"""
    return {
        "target_condition_names": watchlist_sync_manager.target_condition_names,
        "sync_only_target_conditions": watchlist_sync_manager.sync_only_target_conditions,
        "auto_sync_enabled": watchlist_sync_manager.auto_sync_enabled,
        "remove_expired_stocks": watchlist_sync_manager.remove_expired_stocks,
        "expired_threshold_hours": watchlist_sync_manager.expired_threshold_hours
    }

@app.post("/watchlist/sync/config")
async def update_watchlist_sync_config(config: dict):
    """관심종목 동기화 설정 업데이트"""
    try:
        if "target_condition_names" in config:
            watchlist_sync_manager.target_condition_names = config["target_condition_names"]
        if "sync_only_target_conditions" in config:
            watchlist_sync_manager.sync_only_target_conditions = config["sync_only_target_conditions"]
        if "auto_sync_enabled" in config:
            watchlist_sync_manager.auto_sync_enabled = config["auto_sync_enabled"]
        if "remove_expired_stocks" in config:
            watchlist_sync_manager.remove_expired_stocks = config["remove_expired_stocks"]
        if "expired_threshold_hours" in config:
            watchlist_sync_manager.expired_threshold_hours = config["expired_threshold_hours"]
        
        return {"message": "관심종목 동기화 설정이 업데이트되었습니다."}
    except Exception as e:
        logger.error(f"관심종목 동기화 설정 업데이트 오류: {e}")
        raise HTTPException(status_code=500, detail="설정 업데이트 실패")

@app.post("/watchlist/sync/cleanup")
async def cleanup_expired_watchlist_stocks():
    """만료된 관심종목 수동 정리"""
    try:
        await watchlist_sync_manager._cleanup_expired_stocks()
        return {"message": "만료된 관심종목 정리가 완료되었습니다."}
    except Exception as e:
        logger.error(f"만료된 관심종목 정리 오류: {e}")
        raise HTTPException(status_code=500, detail="만료된 관심종목 정리 중 오류가 발생했습니다.")

# ===== 스캘핑 전략 API =====

@app.post("/scalping/start")
async def start_scalping():
    """스캘핑 전략 시작"""
    try:
        await scalping_manager.start_scalping_monitoring()
        return {"message": "스캘핑 전략이 시작되었습니다."}
    except Exception as e:
        logger.error(f"스캘핑 전략 시작 오류: {e}")
        raise HTTPException(status_code=500, detail="스캘핑 전략 시작 중 오류가 발생했습니다.")

@app.post("/scalping/stop")
async def stop_scalping():
    """스캘핑 전략 중지"""
    try:
        await scalping_manager.stop_scalping_monitoring()
        return {"message": "스캘핑 전략이 중지되었습니다."}
    except Exception as e:
        logger.error(f"스캘핑 전략 중지 오류: {e}")
        raise HTTPException(status_code=500, detail="스캘핑 전략 중지 중 오류가 발생했습니다.")

@app.get("/scalping/status")
async def get_scalping_status():
    """스캘핑 전략 상태 조회"""
    try:
        status = await scalping_manager.get_scalping_status()
        return status
    except Exception as e:
        logger.error(f"스캘핑 전략 상태 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="스캘핑 전략 상태 조회 중 오류가 발생했습니다.")

# ===== 매수대기 목록 정리 API =====

@app.post("/cleanup/manual")
async def manual_cleanup():
    """매수대기 목록 수동 정리"""
    try:
        result = await cleanup_scheduler.manual_cleanup()
        return result
    except Exception as e:
        logger.error(f"수동 정리 오류: {e}")
        raise HTTPException(status_code=500, detail="수동 정리 중 오류가 발생했습니다.")

@app.get("/cleanup/status")
async def get_cleanup_status():
    """정리 스케줄러 상태 조회"""
    try:
        status = await cleanup_scheduler.get_cleanup_status()
        return status
    except Exception as e:
        logger.error(f"정리 상태 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="정리 상태 조회 중 오류가 발생했습니다.")

@app.delete("/signals/pending")
async def clear_pending_signals():
    """매수대기 신호 목록 전체 삭제"""
    try:
        deleted_count = 0
        for db in get_db():
            session: Session = db
            try:
                # PENDING 상태인 모든 신호 삭제
                pending_signals = session.query(PendingBuySignal).filter(
                    PendingBuySignal.status == "PENDING"
                ).all()
                
                for signal in pending_signals:
                    session.delete(signal)
                    deleted_count += 1
                
                session.commit()
                logger.info(f"매수대기 신호 {deleted_count}개 삭제 완료")
                break
            except Exception as e:
                logger.error(f"매수대기 신호 삭제 오류: {e}")
                session.rollback()
                continue
        
        return {"message": f"매수대기 신호 {deleted_count}개가 삭제되었습니다."}
    except Exception as e:
        logger.error(f"매수대기 신호 삭제 중 오류: {e}")
        raise HTTPException(status_code=500, detail="매수대기 신호 삭제 중 오류가 발생했습니다.")

@app.delete("/signals/all")
async def clear_all_signals():
    """모든 신호 목록 삭제 (PENDING, ORDERED, FAILED 등)"""
    try:
        deleted_count = 0
        for db in get_db():
            session: Session = db
            try:
                # 모든 신호 삭제
                all_signals = session.query(PendingBuySignal).all()
                
                for signal in all_signals:
                    session.delete(signal)
                    deleted_count += 1
                
                session.commit()
                logger.info(f"모든 신호 {deleted_count}개 삭제 완료")
                break
            except Exception as e:
                logger.error(f"모든 신호 삭제 오류: {e}")
                session.rollback()
                continue
        
        return {"message": f"모든 신호 {deleted_count}개가 삭제되었습니다."}
    except Exception as e:
        logger.error(f"모든 신호 삭제 중 오류: {e}")
        raise HTTPException(status_code=500, detail="모든 신호 삭제 중 오류가 발생했습니다.")

# ===== 전략별 차트 시각화 API =====

@app.get("/chart/strategy/{stock_code}/{strategy_type}")
async def get_strategy_chart(stock_code: str, strategy_type: str, period: str = "1M"):
    """특정 전략 지표가 포함된 차트 생성"""
    try:
        # 1. 키움 API에서 데이터 가져오기
        chart_data = await kiwoom_api.get_stock_chart_data(stock_code, "1D")
        
        if not chart_data:
            raise HTTPException(status_code=404, detail="차트 데이터가 없습니다")
        
        # 2. DataFrame으로 변환
        df = pd.DataFrame(chart_data)
        df['timestamp'] = pd.to_datetime(df['timestamp'])
        df.set_index('timestamp', inplace=True)
        df = df.sort_index()
        
        # 3. 기간에 따른 데이터 필터링
        if period == "1Y":
            df = df.tail(250)
        elif period == "1M":
            df = df.tail(30)
        elif period == "1W":
            df = df.tail(7)
        else:
            df = df.tail(500)
        
        # 4. 컬럼명 변경
        df = df.rename(columns={
            'open': 'Open',
            'high': 'High', 
            'low': 'Low',
            'close': 'Close',
            'volume': 'Volume'
        })
        
        # 5. 전략별 지표 계산
        added_plots = []
        legend_elements = []
        
        if strategy_type.upper() == "MOMENTUM":
            # 모멘텀 계산 (10일 기준)
            df['momentum'] = df['Close'] - df['Close'].shift(10)
            df['momentum_ma'] = df['momentum'].rolling(window=5).mean()
            
            # 0선 추가
            df['zero_line'] = 0
            
            added_plots = [
                mpf.make_addplot(df['momentum'], color='blue', alpha=0.8, width=2, secondary_y=True),
                mpf.make_addplot(df['momentum_ma'], color='red', alpha=0.8, width=1.5, secondary_y=True),
                mpf.make_addplot(df['zero_line'], color='black', alpha=0.5, width=1, linestyle='--', secondary_y=True)
            ]
            
            legend_elements = [
                mlines.Line2D([0], [0], color='blue', lw=2, label='모멘텀'),
                mlines.Line2D([0], [0], color='red', lw=1.5, label='모멘텀 이동평균'),
                mlines.Line2D([0], [0], color='black', lw=1, linestyle='--', label='0선')
            ]
            
        elif strategy_type.upper() == "DISPARITY":
            # 이격도 계산 (20일 이동평균 기준)
            df['ma20'] = df['Close'].rolling(window=20).mean()
            df['disparity'] = (df['Close'] / df['ma20']) * 100
            
            added_plots = [
                mpf.make_addplot(df['ma20'], color='orange', alpha=0.8, width=2),
                mpf.make_addplot(df['disparity'], color='purple', alpha=0.8, width=2, secondary_y=True)
            ]
            
            legend_elements = [
                mlines.Line2D([0], [0], color='orange', lw=2, label='20일 이동평균'),
                mlines.Line2D([0], [0], color='purple', lw=2, label='이격도(%)')
            ]
            
        elif strategy_type.upper() == "BOLLINGER":
            # 볼린저밴드 계산
            bb_indicator = BollingerBands(close=df['Close'], window=20, window_dev=2)
            df['bb_upper'] = bb_indicator.bollinger_hband()
            df['bb_middle'] = bb_indicator.bollinger_mavg()
            df['bb_lower'] = bb_indicator.bollinger_lband()
            
            added_plots = [
                mpf.make_addplot(df['bb_upper'], color='red', alpha=0.7, width=1.5),
                mpf.make_addplot(df['bb_middle'], color='blue', alpha=0.8, width=2),
                mpf.make_addplot(df['bb_lower'], color='red', alpha=0.7, width=1.5)
            ]
            
            legend_elements = [
                mlines.Line2D([0], [0], color='red', lw=1.5, alpha=0.7, label='볼린저밴드 상단'),
                mlines.Line2D([0], [0], color='blue', lw=2, alpha=0.8, label='볼린저밴드 중간'),
                mlines.Line2D([0], [0], color='red', lw=1.5, alpha=0.7, label='볼린저밴드 하단')
            ]
            
        elif strategy_type.upper() == "RSI":
            # RSI 계산
            rsi_indicator = RSIIndicator(close=df['Close'], window=14)
            df['rsi'] = rsi_indicator.rsi()
            
            # RSI 기준선 추가
            df['rsi_70'] = 70
            df['rsi_30'] = 30
            df['rsi_50'] = 50
            
            # 가중평균거래량 계산 (RSI 전략용)
            volume_period = 20
            def calculate_weighted_avg_volume(volumes):
                if len(volumes) == volume_period:
                    weights = list(range(1, len(volumes) + 1))
                    return sum(v * w for v, w in zip(volumes, weights)) / sum(weights)
                else:
                    return float('nan')
            
            df['weighted_avg_volume'] = df['Volume'].rolling(window=volume_period).apply(calculate_weighted_avg_volume)
            
            # 거래량 비율 계산
            df['volume_ratio'] = df['Volume'] / df['weighted_avg_volume']
            
            # 거래량 기준선 추가
            df['volume_threshold'] = 1.5  # 1.5배 기준선
            
            added_plots = [
                mpf.make_addplot(df['rsi'], color='purple', alpha=0.8, width=2, secondary_y=True),
                mpf.make_addplot(df['rsi_70'], color='red', alpha=0.5, width=1, linestyle='--', secondary_y=True),
                mpf.make_addplot(df['rsi_30'], color='blue', alpha=0.5, width=1, linestyle='--', secondary_y=True),
                mpf.make_addplot(df['rsi_50'], color='gray', alpha=0.3, width=1, linestyle=':', secondary_y=True),
                mpf.make_addplot(df['volume_ratio'], color='orange', alpha=0.7, width=1, secondary_y=True),
                mpf.make_addplot(df['volume_threshold'], color='red', alpha=0.5, width=1, linestyle='--', secondary_y=True)
            ]
            
            legend_elements = [
                mlines.Line2D([0], [0], color='purple', lw=2, label='RSI'),
                mlines.Line2D([0], [0], color='red', lw=1, linestyle='--', alpha=0.5, label='과매수(70)'),
                mlines.Line2D([0], [0], color='blue', lw=1, linestyle='--', alpha=0.5, label='과매도(30)'),
                mlines.Line2D([0], [0], color='gray', lw=1, linestyle=':', alpha=0.3, label='중립(50)'),
                mlines.Line2D([0], [0], color='orange', lw=1, label='거래량비율'),
                mlines.Line2D([0], [0], color='red', lw=1, linestyle='--', alpha=0.5, label='거래량기준(1.5배)')
            ]
            
        elif strategy_type.upper() == "CHAIKIN":
            # 차이킨 오실레이터 계산
            df['hlc3'] = (df['High'] + df['Low'] + df['Close']) / 3
            df['clv'] = ((df['Close'] - df['Low']) - (df['High'] - df['Close'])) / (df['High'] - df['Low'])
            df['clv'] = df['clv'].fillna(0)
            df['ad'] = (df['clv'] * df['Volume']).cumsum()
            
            # 차이킨 오실레이터 (3일 MA - 10일 MA)
            df['ad_short_ma'] = df['ad'].rolling(window=3).mean()
            df['ad_long_ma'] = df['ad'].rolling(window=10).mean()
            df['chaikin_oscillator'] = df['ad_short_ma'] - df['ad_long_ma']
            
            # 기준선 추가
            df['zero_line'] = 0
            
            added_plots = [
                mpf.make_addplot(df['chaikin_oscillator'], color='orange', alpha=0.8, width=2, secondary_y=True),
                mpf.make_addplot(df['zero_line'], color='gray', alpha=0.5, width=1, linestyle='--', secondary_y=True)
            ]
            
            legend_elements = [
                mlines.Line2D([0], [0], color='orange', lw=2, label='차이킨 오실레이터'),
                mlines.Line2D([0], [0], color='gray', lw=1, linestyle='--', alpha=0.5, label='기준선(0)')
            ]
        
        else:
            raise HTTPException(status_code=400, detail=f"지원하지 않는 전략 타입입니다: {strategy_type}")
        
        # 6. 색상 설정
        mc = mpf.make_marketcolors(
            up="red",
            down="blue",
            volume="inherit"
        )
        
        # 7. 스타일 설정
        s = mpf.make_mpf_style(
            base_mpf_style="charles",
            marketcolors=mc,
            gridaxis='both',
            y_on_right=True,
            facecolor='white',
            edgecolor='black'
        )
        
        # 8. 차트 생성
        buf = io.BytesIO()
        
        # 전략에 따라 secondary_y 사용 여부 결정
        use_secondary_y = strategy_type.upper() in ["MOMENTUM", "DISPARITY", "RSI", "CHAIKIN"]
        
        fig, axes = mpf.plot(
            data=df,
            type='candle',
            style=s,
            figratio=(18, 10),
            mav=(20, 60),
            volume=True,
            scale_width_adjustment=dict(volume=0.6, candle=1.2),
            addplot=added_plots,
            savefig=dict(fname=buf, format='png', dpi=200, bbox_inches='tight'),
            returnfig=True,
            tight_layout=True
        )
        
        # 9. 범례 추가
        if fig and axes and len(axes) > 0:
            try:
                # 기본 범례 요소 추가
                base_legend_elements = [
                    mlines.Line2D([0], [0], color='blue', lw=1, label='20일 이평선'),
                    mlines.Line2D([0], [0], color='orange', lw=1, label='60일 이평선')
                ]
                
                all_legend_elements = legend_elements + base_legend_elements
                
                axes[0].legend(
                    handles=all_legend_elements,
                    loc='upper left',
                    fontsize=10,
                    frameon=True,
                    fancybox=True,
                    shadow=True,
                    ncol=2,
                    bbox_to_anchor=(0, 1)
                )
            except Exception as e:
                logger.warning(f"범례 추가 실패: {e}")
        
        # 10. 이미지 반환
        buf.seek(0)
        image_data = buf.getvalue()
        buf.close()
        
        # Base64 인코딩
        image_base64 = base64.b64encode(image_data).decode('utf-8')
        
        return {
            "image": f"data:image/png;base64,{image_base64}",
            "strategy_type": strategy_type.upper(),
            "stock_code": stock_code,
            "period": period
        }
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"전략 차트 생성 오류: {e}")
        raise HTTPException(status_code=500, detail="전략 차트 생성 중 오류가 발생했습니다.")

@app.get("/chart/strategy/{stock_code}")
async def get_all_strategies_chart(stock_code: str, period: str = "1M"):
    """모든 전략 지표가 포함된 종합 차트 생성"""
    try:
        # 1. 키움 API에서 데이터 가져오기
        chart_data = await kiwoom_api.get_stock_chart_data(stock_code, "1D")
        
        if not chart_data:
            raise HTTPException(status_code=404, detail="차트 데이터가 없습니다")
        
        # 2. DataFrame으로 변환
        df = pd.DataFrame(chart_data)
        df['timestamp'] = pd.to_datetime(df['timestamp'])
        df.set_index('timestamp', inplace=True)
        df = df.sort_index()
        
        # 3. 기간에 따른 데이터 필터링
        if period == "1Y":
            df = df.tail(250)
        elif period == "1M":
            df = df.tail(30)
        elif period == "1W":
            df = df.tail(7)
        else:
            df = df.tail(500)
        
        # 4. 컬럼명 변경
        df = df.rename(columns={
            'open': 'Open',
            'high': 'High', 
            'low': 'Low',
            'close': 'Close',
            'volume': 'Volume'
        })
        
        # 5. 모든 전략 지표 계산
        # 모멘텀
        df['momentum'] = df['Close'] - df['Close'].shift(10)
        
        # 이격도
        df['ma20'] = df['Close'].rolling(window=20).mean()
        df['disparity'] = (df['Close'] / df['ma20']) * 100
        
        # 볼린저밴드
        bb_indicator = BollingerBands(close=df['Close'], window=20, window_dev=2)
        df['bb_upper'] = bb_indicator.bollinger_hband()
        df['bb_middle'] = bb_indicator.bollinger_mavg()
        df['bb_lower'] = bb_indicator.bollinger_lband()
        
        # RSI
        rsi_indicator = RSIIndicator(close=df['Close'], window=14)
        df['rsi'] = rsi_indicator.rsi()
        
        # 차이킨 오실레이터
        df['hlc3'] = (df['High'] + df['Low'] + df['Close']) / 3
        df['clv'] = ((df['Close'] - df['Low']) - (df['High'] - df['Close'])) / (df['High'] - df['Low'])
        df['clv'] = df['clv'].fillna(0)
        df['ad'] = (df['clv'] * df['Volume']).cumsum()
        df['ad_short_ma'] = df['ad'].rolling(window=3).mean()
        df['ad_long_ma'] = df['ad'].rolling(window=10).mean()
        df['chaikin_oscillator'] = df['ad_short_ma'] - df['ad_long_ma']
        
        # 6. 차트 플롯 설정
        added_plots = [
            # 볼린저밴드
            mpf.make_addplot(df['bb_upper'], color='red', alpha=0.5, width=1),
            mpf.make_addplot(df['bb_middle'], color='blue', alpha=0.7, width=1.5),
            mpf.make_addplot(df['bb_lower'], color='red', alpha=0.5, width=1),
            # 이동평균
            mpf.make_addplot(df['ma20'], color='orange', alpha=0.8, width=2),
        ]
        
        # 7. 색상 설정
        mc = mpf.make_marketcolors(
            up="red",
            down="blue",
            volume="inherit"
        )
        
        # 8. 스타일 설정
        s = mpf.make_mpf_style(
            base_mpf_style="charles",
            marketcolors=mc,
            gridaxis='both',
            y_on_right=True,
            facecolor='white',
            edgecolor='black'
        )
        
        # 9. 차트 생성
        buf = io.BytesIO()
        fig, axes = mpf.plot(
            data=df,
            type='candle',
            style=s,
            figratio=(18, 10),
            mav=(20, 60),
            volume=True,
            scale_width_adjustment=dict(volume=0.6, candle=1.2),
            addplot=added_plots,
            savefig=dict(fname=buf, format='png', dpi=200, bbox_inches='tight'),
            returnfig=True,
            tight_layout=True
        )
        
        # 10. 범례 추가
        if fig and axes and len(axes) > 0:
            try:
                legend_elements = [
                    mlines.Line2D([0], [0], color='red', lw=1, alpha=0.5, label='볼린저밴드 상/하단'),
                    mlines.Line2D([0], [0], color='blue', lw=1.5, alpha=0.7, label='볼린저밴드 중간'),
                    mlines.Line2D([0], [0], color='orange', lw=2, alpha=0.8, label='20일 이동평균'),
                    mlines.Line2D([0], [0], color='blue', lw=1, label='20일 이평선'),
                    mlines.Line2D([0], [0], color='orange', lw=1, label='60일 이평선')
                ]
                
                axes[0].legend(
                    handles=legend_elements,
                    loc='upper left',
                    fontsize=10,
                    frameon=True,
                    fancybox=True,
                    shadow=True,
                    ncol=2,
                    bbox_to_anchor=(0, 1)
                )
            except Exception as e:
                logger.warning(f"범례 추가 실패: {e}")
        
        # 11. 이미지 반환
        buf.seek(0)
        image_data = buf.getvalue()
        buf.close()
        
        # Base64 인코딩
        image_base64 = base64.b64encode(image_data).decode('utf-8')
        
        return {
            "image": f"data:image/png;base64,{image_base64}",
            "stock_code": stock_code,
            "period": period,
            "strategies": ["MOMENTUM", "DISPARITY", "BOLLINGER", "RSI", "CHAIKIN"]
        }
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"종합 전략 차트 생성 오류: {e}")
        raise HTTPException(status_code=500, detail="종합 전략 차트 생성 중 오류가 발생했습니다.")


# ===== 손절/익절 모니터링 API =====

@app.get("/stop-loss/status")
async def get_stop_loss_status():
    """손절/익절 모니터링 상태 조회"""
    try:
        status = await stop_loss_manager.get_monitoring_status()
        return status
    except Exception as e:
        logger.error(f"손절/익절 모니터링 상태 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="손절/익절 모니터링 상태 조회 중 오류가 발생했습니다.")

@app.post("/stop-loss/reconcile")
async def reconcile_stop_loss():
    """키움 계좌 잔고 기준 매도 체결 확정 및 포지션 DB 동기화."""
    try:
        await stop_loss_manager._reconcile_sell_orders_and_holdings()
        return {"success": True, "message": "계좌 잔고와 포지션 동기화 완료"}
    except Exception as e:
        logger.error(f"손절/익절 동기화 오류: {e}")
        raise HTTPException(status_code=500, detail="포지션 동기화 중 오류가 발생했습니다.")

@app.post("/stop-loss/start")
async def start_stop_loss_monitoring():
    """손절/익절 모니터링 시작"""
    try:
        _schedule_stop_loss_monitoring()
        if stop_loss_manager.monitoring_task_running():
            logger.info("🛡️ [API] 손절/익절 모니터링 시작 요청")
            return {"message": "손절/익절 모니터링이 시작되었습니다.", "is_running": True}
        else:
            return {"message": "손절/익절 모니터링이 이미 실행 중입니다.", "is_running": True}
    except Exception as e:
        logger.error(f"손절/익절 모니터링 시작 오류: {e}")
        raise HTTPException(status_code=500, detail="손절/익절 모니터링 시작 중 오류가 발생했습니다.")

@app.post("/stop-loss/stop")
async def stop_stop_loss_monitoring():
    """손절/익절 모니터링 중지"""
    try:
        await stop_loss_manager.stop_monitoring()
        logger.info("🛡️ [API] 손절/익절 모니터링 중지 요청")
        return {"message": "손절/익절 모니터링이 중지되었습니다.", "is_running": False}
    except Exception as e:
        logger.error(f"손절/익절 모니터링 중지 오류: {e}")
        raise HTTPException(status_code=500, detail="손절/익절 모니터링 중지 중 오류가 발생했습니다.")

@app.post("/positions/update-prices")
async def update_positions_prices():
    """키움 잔고 기준 포지션 동기화 (체결 확인 + 현재가·평가손익)."""
    try:
        logger.info("📊 [API] Position 동기화 요청")
        await stop_loss_manager.sync_holdings_from_api()
        return {"message": "포지션 동기화가 완료되었습니다."}
    except Exception as e:
        logger.error(f"Position 현재가 업데이트 오류: {e}")
        raise HTTPException(status_code=500, detail="Position 현재가 업데이트 중 오류가 발생했습니다.")

@app.post("/positions/sync-actual-buy-amount")
async def sync_actual_buy_amount():
    """키움 kt00004 잔고 → 포지션 매입금액·평가손익 동기화."""
    try:
        await stop_loss_manager.sync_holdings_from_api()
        for db in get_db():
            session: Session = db
            from core.models import Position
            updated = session.query(Position).filter(
                Position.status == "HOLDING",
                Position.actual_buy_amount.isnot(None),
            ).count()
            break
        return {
            "message": f"포지션 API 동기화 완료: {updated}개",
            "updated_count": updated,
            "success": True,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"포지션 API 동기화 오류: {e}")
        raise HTTPException(status_code=500, detail=f"포지션 동기화 중 오류: {str(e)}")

@app.get("/positions/")
async def get_positions(status: str = "HOLDING", limit: int = 50, with_levels: bool = False, live: bool = False):
    """포지션 목록 조회. with_levels=true 시 청산 레벨 포함(live=false면 DB만, 빠름)."""
    try:
        from utils.api_traffic_guard import should_defer_dashboard_live
        if live and should_defer_dashboard_live():
            live = False
        # live=false(DB 폴링)는 동기화 생략 — NXT 구간 종목당 sleep으로 목록이 타임아웃되던 문제 방지.
        # 잔고·현재가 동기화는 손절 모니터 루프와 live=true 갱신에서만 수행.
        if live:
            await stop_loss_manager.sync_holdings_from_api(force=True)

        positions = []
        global_settings = None
        for db in get_db():
            session: Session = db
            from core.models import AutoTradeSettings, Position
            global_settings = get_auto_trade_settings_row(session)
            query = session.query(Position)
            if status != "ALL":
                query = query.filter(Position.status == status)
            positions = query.order_by(Position.buy_time.desc()).limit(min(limit, 100)).all()
            break

        items = []
        pending_sell_ids: set = set()
        manual_avg_down_by_pos: Dict[int, Dict[str, Any]] = {}
        if positions:
            pos_ids = [p.id for p in positions]
            for db in get_db():
                session: Session = db
                from core.models import SellOrder
                rows = session.query(SellOrder.position_id).filter(
                    SellOrder.position_id.in_(pos_ids),
                    SellOrder.status.in_(("PENDING", "ORDERED")),
                ).distinct().all()
                pending_sell_ids = {r[0] for r in rows}
                break
            for db in get_db():
                session: Session = db
                from utils.position_buy_fills import manual_avg_down_state
                for pos in positions:
                    fallback = int(pos.actual_buy_amount or pos.buy_amount or 0)
                    manual_avg_down_by_pos[pos.id] = manual_avg_down_state(
                        session, pos.id, fallback,
                    )
                break

        # live + with_levels: 잔고 API 1회만 조회 후 종목별 재사용 (N+1 방지)
        shared_holdings = None
        if live and with_levels and positions:
            try:
                shared_holdings, _ = await stop_loss_manager._fetch_balance_holdings()
            except Exception as e:
                logger.warning(f"포지션 목록용 잔고 캐시 조회 실패: {e}")

        for pos in positions:
            buy_amt = pos.actual_buy_amount or pos.buy_amount
            avg_price = pos.buy_price
            if (not avg_price or avg_price <= 0) and buy_amt and pos.buy_quantity:
                avg_price = int(round(buy_amt / pos.buy_quantity))
            avg_down_state = manual_avg_down_by_pos.get(
                pos.id, {"baseline_amount": int(buy_amt or 0), "done": False},
            )
            avg_down_pct = float(
                getattr(global_settings, "manual_avg_down_pct", 50.0) or 50.0
            )
            avg_down_amount = int(avg_down_state["baseline_amount"] * avg_down_pct / 100.0)
            strategy_key = getattr(pos, "strategy_key", None)
            strategy_stop_loss_rate = stop_loss_manager.strategy_stop_loss_rate(
                global_settings, strategy_key,
            )
            stop_policy = NO_STOP_STRATEGIES.get(str(strategy_key or "").strip().lower())
            row = {
                "id": pos.id,
                "stock_code": pos.stock_code,
                "stock_name": pos.stock_name,
                "buy_price": avg_price,
                "avg_buy_price": avg_price,
                "buy_quantity": pos.buy_quantity,
                "buy_amount": buy_amt,
                "current_price": pos.current_price,
                "current_profit_loss": pos.current_profit_loss,
                "current_profit_loss_rate": pos.current_profit_loss_rate,
                "stop_loss_rate": (
                    strategy_stop_loss_rate
                    if strategy_stop_loss_rate is not None and pos.status == "HOLDING"
                    else pos.stop_loss_rate
                ),
                "take_profit_rate": (
                    global_settings.take_profit_rate
                    if global_settings and pos.status == "HOLDING"
                    else pos.take_profit_rate
                ),
                "applied_stop_loss_rate": (
                    strategy_stop_loss_rate
                    if strategy_stop_loss_rate is not None
                    else pos.stop_loss_rate
                ),
                "applied_take_profit_rate": (
                    global_settings.take_profit_rate if global_settings else pos.take_profit_rate
                ),
                "stop_loss_price": pos.stop_loss_price,
                "peak_price": pos.peak_price,
                "status": pos.status,
                "signal_id": pos.signal_id,
                "condition_id": pos.condition_id,
                "strategy_key": strategy_key,
                "actual_buy_amount": pos.actual_buy_amount,
                "amount_source": "kiwoom_api" if pos.actual_buy_amount else "db",
                "buy_time": utc_naive_to_api_iso(pos.buy_time),
                "sell_time": utc_naive_to_api_iso(pos.sell_time),
                "last_monitored": utc_naive_to_api_iso(pos.last_monitored),
                "pending_sell": pos.id in pending_sell_ids,
                "manual_avg_down_done": bool(avg_down_state["done"]),
                "manual_avg_down_pct": avg_down_pct,
                "manual_avg_down_amount": avg_down_amount,
            }
            if stop_policy:
                row.update(stop_policy=stop_policy, stop_loss_rate=None, applied_stop_loss_rate=None,
                           take_profit_rate=None, applied_take_profit_rate=None, stop_loss_price=None)
            if with_levels and pos.status == "HOLDING":
                try:
                    ex = await stop_loss_manager.compute_exit_levels(
                        pos, live=live, holdings_map=shared_holdings,
                    )
                    row["exit_levels"] = stop_loss_manager.overlay_global_exit_settings(
                        ex, avg_price, global_settings, strategy_key,
                    )
                    ex = row["exit_levels"]
                    if ex.get("current_price"):
                        row["current_price"] = ex["current_price"]
                    if ex.get("peak_price"):
                        row["peak_price"] = ex["peak_price"]
                    # live=false일 때 exit_levels가 잘못된 재계산값으로 DB PnL을 덮어쓰지 않음
                    if live:
                        if ex.get("profit_loss") is not None:
                            row["current_profit_loss"] = ex["profit_loss"]
                        if ex.get("profit_loss_rate") is not None:
                            row["current_profit_loss_rate"] = ex["profit_loss_rate"]
                except Exception as e:
                    logger.warning(f"청산 레벨 계산 실패 {pos.stock_name}: {e}")
                    row["exit_levels"] = {}
            items.append(row)

        # 보유 종목명 옆 테마 칩용 — 중요 태그 top 3
        if items:
            try:
                codes = [str(it.get("stock_code") or "") for it in items]
                theme_map = get_theme_map_by_codes(codes, theme_limit=3, keyword_limit=0)
                for it in items:
                    code = str(it.get("stock_code") or "").replace("A", "").strip().zfill(6)
                    tags = theme_map.get(code) or {}
                    it["themes"] = tags.get("themes") or []
                    it["theme_items"] = tags.get("theme_items") or []
                    it["theme_text"] = tags.get("theme_text") or ""
            except Exception as theme_err:
                logger.warning(f"포지션 테마 enrichment 스킵: {theme_err}")

        # 하위 호환: 기존 클라이언트가 positions 키를 기대하는 경우를 위해 동일 데이터 제공
        return JSONResponse(
            content={
                "items": items,
                "positions": items,
                "total": len(items),
                "status": status,
            },
            headers={"Cache-Control": "no-store"},
        )
    except Exception as e:
        logger.error(f"포지션 목록 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="포지션 목록 조회 중 오류가 발생했습니다.")


@app.get("/positions/intraday-sparklines")
async def get_position_intraday_sparklines(codes: str = ""):
    """보유 종목 당일 분봉 스파크라인 (15분봉 종가, 서버·키움 캐시 활용)."""
    from utils.intraday_sparkline import bars_to_sparkline, today_kst_date
    from utils.api_traffic_guard import APIPriority

    raw = [c.strip().replace("A", "") for c in (codes or "").split(",") if c.strip()]
    seen: set = set()
    code_list: List[str] = []
    for c in raw:
        if len(c) == 6 and c.isalnum() and c not in seen:
            seen.add(c)
            code_list.append(c)
        if len(code_list) >= 10:
            break

    trade_date = today_kst_date()
    sparklines: Dict[str, Any] = {}
    errors: Dict[str, str] = {}

    for code in code_list:
        try:
            result = await kiwoom_api.get_intraday_chart_for_date(
                code, trade_date, tic_scope="15", max_pages=1,
                # 보유카드 차트는 사용자 체감 UI — 스캔 버스트에 LOW로 즉시 거절되지 않게
                priority=APIPriority.NORMAL,
            )
            sp = bars_to_sparkline(result.get("bars") or [])
            if sp:
                sparklines[code] = sp
            elif result.get("error"):
                errors[code] = str(result["error"])
        except Exception as e:
            errors[code] = str(e)
        if len(code_list) > 1:
            await asyncio.sleep(0.05)

    return {
        "success": bool(sparklines),
        "date": trade_date,
        "interval": "15M",
        "sparklines": sparklines,
        "errors": errors,
    }


@app.get("/sell-orders/")
async def get_sell_orders(status: str = "ALL", limit: int = 50):
    """매도 주문 목록 조회"""
    try:
        orders = []
        for db in get_db():
            session: Session = db
            from core.models import SellOrder
            from utils.stock_exit_replay import STRATEGY_LABELS, _normalize_strategy

            query = session.query(SellOrder)
            if status != "ALL":
                query = query.filter(SellOrder.status == status)
            rows = query.order_by(SellOrder.created_at.desc()).limit(limit).all()
            pos_ids = [o.position_id for o in rows if o.position_id]
            strategy_by_pos: Dict[int, Optional[str]] = {}
            buy_price_by_pos: Dict[int, Optional[int]] = {}
            buy_time_by_pos: Dict[int, Optional[datetime]] = {}
            current_price_by_pos: Dict[int, Optional[int]] = {}
            if pos_ids:
                for pid, sk, bp, bt, cp in (
                    session.query(
                        Position.id,
                        Position.strategy_key,
                        Position.buy_price,
                        Position.buy_time,
                        Position.current_price,
                    )
                    .filter(Position.id.in_(pos_ids))
                    .all()
                ):
                    strategy_by_pos[int(pid)] = sk
                    buy_price_by_pos[int(pid)] = int(bp) if bp else None
                    buy_time_by_pos[int(pid)] = bt
                    current_price_by_pos[int(pid)] = int(cp) if cp else None
            from utils.position_sell_backfill import effective_sell_price
            from utils.sell_reason_labels import sell_reason_ko
            for order in rows:
                raw_sk = strategy_by_pos.get(int(order.position_id)) if order.position_id else None
                strategy_key = _normalize_strategy(raw_sk) if raw_sk else None
                buy_price = buy_price_by_pos.get(int(order.position_id)) if order.position_id else None
                buy_time = buy_time_by_pos.get(int(order.position_id)) if order.position_id else None
                fallback_px = current_price_by_pos.get(int(order.position_id)) if order.position_id else None
                qty = int(order.sell_quantity or 0)
                sell_px = effective_sell_price(
                    order, buy_price=buy_price, fallback_price=fallback_px,
                )
                sell_px_int = int(sell_px) if sell_px else 0
                gross = (
                    (sell_px_int - int(buy_price)) * qty
                    if buy_price and sell_px_int and qty > 0
                    else None
                )
                fee = getattr(order, "trading_commission", None)
                tax = getattr(order, "transaction_tax", None)
                orders.append(
                    {
                        "id": order.id,
                        "position_id": order.position_id,
                        "stock_code": order.stock_code,
                        "stock_name": order.stock_name,
                        "buy_price": buy_price,
                        "buy_time": utc_naive_to_api_iso(buy_time) if buy_time else None,
                        "sell_price": sell_px_int or order.sell_price,
                        "sell_quantity": order.sell_quantity,
                        "sell_amount": order.sell_amount,
                        "sell_reason": order.sell_reason,
                        "sell_reason_detail": order.sell_reason_detail,
                        "sell_reason_label": sell_reason_ko(
                            order.sell_reason,
                            profit_loss=order.profit_loss,
                            profit_loss_rate=order.profit_loss_rate,
                            detail=order.sell_reason_detail,
                        ),
                        "gross_profit_loss": gross,
                        "trading_commission": int(fee) if fee is not None else None,
                        "transaction_tax": int(tax) if tax is not None else None,
                        "profit_loss": order.profit_loss,
                        "profit_loss_rate": order.profit_loss_rate,
                        "status": order.status,
                        "created_at": utc_naive_to_api_iso(order.created_at),
                        "ordered_at": utc_naive_to_api_iso(order.ordered_at),
                        "completed_at": utc_naive_to_api_iso(order.completed_at),
                        "strategy_key": strategy_key,
                        "strategy_label": (
                            STRATEGY_LABELS.get(strategy_key) if strategy_key else None
                        ),
                    }
                )
            break
        
        return {
            "items": orders,
            "total": len(orders),
            "status": status
        }
    except Exception as e:
        logger.error(f"매도 주문 목록 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="매도 주문 목록 조회 중 오류가 발생했습니다.")

@app.get("/performance/stats")
async def get_performance_stats(
    seed: int = 10000000,
    source: str = "db",
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
):
    """매도 청산 기준 실현손익 성과 통계.

    source=db:   앱 DB 포지션 청산 (1포지션 완전 청산 = 1건, 검증 페이지와 동일 기준)
    source=auto: DB 우선 → ka10073(종목별) → ka10074(일별)
    """
    try:
        from datetime import timedelta

        from utils.performance_stats import (
            compute_performance,
            period_from_trades,
            trades_from_daily_realized_pnl,
            trades_from_db_closures,
            trades_from_realized_pnl,
        )
        from api.kiwoom_api import _parse_kiwoom_int

        source = (source or "db").lower()
        if source not in ("auto", "db"):
            raise HTTPException(status_code=400, detail="source는 auto 또는 db 여야 합니다.")

        KIWOOM_PNL_MAX_DAYS = 90
        end_dt = (end_date or kst_today().strftime("%Y%m%d")).replace("-", "")
        end_base = datetime.strptime(end_dt, "%Y%m%d")
        strt_dt = (start_date.replace("-", "") if start_date
                   else (end_base - timedelta(days=KIWOOM_PNL_MAX_DAYS)).strftime("%Y%m%d"))
        min_strt = (end_base - timedelta(days=KIWOOM_PNL_MAX_DAYS)).strftime("%Y%m%d")
        if strt_dt < min_strt:
            strt_dt = min_strt

        kiwoom_period = {"start": strt_dt, "end": end_dt}

        performance_base_asset = 0
        performance_base_source = None

        def _respond(trades, pipeline, data_source, account_total=None, note=None, period=None):
            base_asset = performance_base_asset or seed
            out = compute_performance(trades, base_asset, pipeline, data_source)
            out["base_asset"] = base_asset
            out["base_asset_source"] = performance_base_source or "query_fallback"
            out["period"] = period or kiwoom_period
            if account_total is not None:
                out["account_realized_net"] = account_total
            if note:
                out["note"] = note
            return out

        from core.models import Position, SellOrder

        sell_rows, pos_rows = [], []
        latest_balance_snapshot = None
        for db in get_db():
            session: Session = db
            sell_rows = session.query(SellOrder).order_by(SellOrder.completed_at.asc()).all()
            pos_rows = session.query(Position).order_by(Position.sell_time.asc()).all()
            latest_balance_snapshot = (
                session.query(AccountBalanceSnapshot)
                .order_by(AccountBalanceSnapshot.as_of_date.desc())
                .first()
            )
            break

        db_trades = trades_from_db_closures(sell_rows, pos_rows)
        db_period = period_from_trades(db_trades)

        # 성과율의 분모는 고정 시드가 아니라 현재 키움 계좌평가자산을 사용한다.
        # 실시간 조회가 불가능하면 가장 최근 장마감 스냅샷, 마지막으로 쿼리 seed를 쓴다.
        try:
            balance = await get_account_balance()
            breakdown = (balance or {}).get("balance_breakdown") or {}
            performance_base_asset = _balance_int(
                breakdown.get("total_asset")
                or (balance or {}).get("prsm_dpst_aset_amt")
                or breakdown.get("deposit_asset_eval")
                or (balance or {}).get("aset_evlt_amt")
            )
            if performance_base_asset > 0:
                performance_base_source = "kiwoom_account_evaluation"
        except Exception as balance_error:
            logger.warning(f"성과 통계 계좌평가자산 조회 실패: {balance_error}")

        if performance_base_asset <= 0 and latest_balance_snapshot:
            performance_base_asset = int(
                latest_balance_snapshot.estimated_deposit_asset
                or latest_balance_snapshot.asset_evaluation
                or 0
            )
            if performance_base_asset > 0:
                performance_base_source = "latest_account_snapshot"

        if source == "db":
            return _respond(
                db_trades, "db", "app",
                note="포지션 청산 완료 기준 · 검증 페이지와 동일",
                period=db_period or kiwoom_period,
            )

        account_total = None
        res74 = {"success": False, "items": []}

        if db_trades:
            res74 = await kiwoom_api.get_daily_realized_pnl(strt_dt, end_dt)
            if res74.get("success"):
                account_total = _parse_kiwoom_int(res74.get("rlzt_pl"))
            return _respond(
                db_trades, "db", "app",
                account_total,
                note="앱 청산 기록 (포지션 1건 = 청산 1건)",
                period=db_period or kiwoom_period,
            )

        res74 = await kiwoom_api.get_daily_realized_pnl(strt_dt, end_dt)
        if res74.get("success"):
            account_total = _parse_kiwoom_int(res74.get("rlzt_pl"))

        res73 = await kiwoom_api.get_daily_stock_realized_pnl(strt_dt, end_dt, stk_cd="")
        if res73.get("success"):
            trades = trades_from_realized_pnl(res73.get("items") or [])
            if trades:
                return _respond(
                    trades, "api_stock", "kiwoom", account_total,
                    note="키움 체결 단위(분할매도 시 건수 증가)",
                )

        if res74.get("success"):
            trades = trades_from_daily_realized_pnl(res74.get("items") or [])
            if trades:
                return _respond(
                    trades, "api_daily", "kiwoom", account_total,
                    "종목별 내역 없음 — 일별 실현손익 사용 (승률은 일 단위)",
                )

        return _respond([], "empty", "none", account_total, period=kiwoom_period)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"성과 통계 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="성과 통계 조회 중 오류가 발생했습니다.")

@app.get("/screener/candidates")
async def get_screener_candidates(
    market: str = "000",
    limit: int = Config.SCREENER_CANDIDATE_LIMIT,
    exclude_etf: bool = True,
):
    """스크리너 후보 종목 조회.
    당일거래대금순(ka10030, sort_tp=3) 상위만 반환한다. (레거시 — 조건식 미사용)
    ETF/ETN/레버리지/인버스/곱버스·등락 밴드 밖(기본 3.3%≤등락<12%)·거래대금 미달
    (기본 20억 미만)은 API·후처리 단계에서 제외된다.
    """
    try:
        res = await kiwoom_api.get_volume_rank(market=market, sort_tp="3", limit=limit, screener_filters=True)
        if not res.get("success"):
            return {
                "success": False,
                "error": res.get("error", "조회 실패"),
                "items": [],
                "selected": [],
                "total": 0,
                "selected_count": 0,
                "raw_count": 0,
                "excluded_etf_count": 0,
                "excluded_negative_count": 0,
                "excluded_overheat_count": 0,
                "excluded_low_amount_count": 0,
            }

        raw_items = (res.get("items") or [])[: max(1, int(limit or 50))]
        filtered, extra_excluded = KiwoomAPI._post_filter_screener_items(raw_items)
        raw_count = int(res.get("raw_count") or 0)
        excluded_etf_count = int(res.get("excluded_etf_count") or 0) + extra_excluded
        excluded_negative_count = int(res.get("excluded_negative_count") or 0)
        excluded_overheat_count = int(res.get("excluded_overheat_count") or 0)
        excluded_low_amount_count = int(res.get("excluded_low_amount_count") or 0)

        from utils.fundamental_mart_store import get_latest_map_by_codes as get_fundamental_map

        codes = []
        for it in filtered:
            code = str(it.get("stock_code") or "").replace("A", "").zfill(6)
            if code and code != "000000":
                codes.append(code)
                it["source"] = it.get("source") or "screener"
        fundamental_map = get_fundamental_map(codes)
        try:
            theme_map = get_theme_map_by_codes(codes)
        except Exception as theme_err:
            logger.warning(f"스크리너 테마 enrichment 스킵: {theme_err}")
            theme_map = {}

        candidates = []
        for it in sorted(filtered, key=lambda row: -(row.get("trade_amount") or 0)):
            code = str(it.get("stock_code") or "").replace("A", "").zfill(6)
            row = dict(it)
            fundamental = fundamental_map.get(code) or {}
            row["included"] = True
            row["market_cap"] = fundamental.get("market_cap")
            row["per"] = fundamental.get("per")
            row["pbr"] = fundamental.get("pbr")
            row["roe"] = fundamental.get("roe")
            tags = theme_map.get(code) or {}
            row["themes"] = tags.get("themes") or []
            row["theme_items"] = tags.get("theme_items") or []
            row["keywords"] = tags.get("keywords") or []
            row["theme_text"] = tags.get("theme_text") or ""
            row["keyword_text"] = tags.get("keyword_text") or ""
            row["tag_freshness"] = tags.get("tag_freshness")
            candidates.append(row)

        return {
            "success": True,
            "items": candidates,
            "selected": candidates,
            "total": len(candidates),
            "selected_count": len(candidates),
            "raw_count": raw_count,
            "excluded_etf_count": excluded_etf_count,
            "excluded_negative_count": excluded_negative_count,
            "excluded_overheat_count": excluded_overheat_count,
            "excluded_low_amount_count": excluded_low_amount_count,
            "excluded_per_count": 0,
            "condition_names": [],
            "condition_count": 0,
            "condition_in_top_count": 0,
            "condition_errors": [],
            "filter": {
                "stocks_only": True,
                "exclude_etf_family": True,
                "positive_change_only": True,
                "min_change_rate": res.get("min_change_rate"),
                "max_change_rate": res.get("max_change_rate"),
                "min_trade_amount_eok": res.get("min_trade_amount_eok"),
                "candidate_limit": limit,
                "api": res.get("api_filters"),
            },
            "candidate_limit": limit,
            "min_change_rate": res.get("min_change_rate"),
            "max_change_rate": res.get("max_change_rate"),
            "min_trade_amount_eok": res.get("min_trade_amount_eok"),
        }
    except Exception as e:
        logger.error(f"스크리너 후보 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="스크리너 후보 조회 중 오류가 발생했습니다.")


@app.get("/sangtta/candidates")
async def get_sangtta_candidates(limit: Optional[int] = None):
    """상따 전용 후보 조회 — ka10027 등락률상위 풀에서 거래대금순 상위 N."""
    try:
        sang_limit = max(1, int(limit or Config.SANGTTA_CANDIDATE_LIMIT or 20))
        sang_limit = min(sang_limit, 100)
        sang_pool = max(sang_limit * 5, 100)
        res = await kiwoom_api.get_change_rate_rank(
            limit=sang_pool,
            sangtta_filters=True,
        )
        if not res.get("success"):
            return {
                "success": False,
                "error": res.get("error") or "등락률상위 조회 실패",
                "items": [],
                "total": 0,
            }

        raw_items = res.get("items") or []
        items = KiwoomAPI.cap_by_trade_amount(raw_items, sang_limit)
        codes = [it.get("stock_code") for it in items if it.get("stock_code")]
        from utils.fundamental_mart_store import get_latest_map_by_codes as get_fundamental_map
        fundamental_map = get_fundamental_map(codes) if codes else {}
        try:
            theme_map = get_theme_map_by_codes(codes)
        except Exception:
            theme_map = {}

        out = []
        for it in items:
            code = it.get("stock_code")
            fm = (fundamental_map.get(code) or {})
            tags = theme_map.get(code) or {}
            row = {
                "stock_code": code,
                "stock_name": it.get("stock_name"),
                "current_price": it.get("current_price"),
                "change_rate": it.get("change_rate"),
                "volume": it.get("volume"),
                "trade_amount": it.get("trade_amount"),
                "market_cap": fm.get("market_cap"),
                "per": fm.get("per"),
                "pbr": fm.get("pbr"),
                "themes": tags.get("themes") or [],
                "theme_items": tags.get("theme_items") or [],
                "source": "sangtta",
                "universe": "ka10027",
            }
            out.append(row)

        min_chg = res.get("min_change_rate")
        excl_etf = int(res.get("excluded_etf_count") or 0)
        log_activity(
            "SCANNER",
            f"상따 후보 조회 — {len(out)}개 (등락≥{min_chg}% · 거래대금순 상위 {sang_limit} · 풀 {len(raw_items)} · ETF제외 {excl_etf})",
            "info",
        )
        return {
            "success": True,
            "items": out,
            "total": len(out),
            "pool_count": len(raw_items),
            "candidate_limit": sang_limit,
            "min_change_rate": min_chg,
            "excluded_etf_count": excl_etf,
            "excluded_low_chg_count": res.get("excluded_low_chg_count"),
            "api_filters": res.get("api_filters"),
        }
    except Exception as e:
        logger.error(f"상따 후보 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="상따 후보 조회 중 오류가 발생했습니다.")

@app.get("/breakout/candidates")
async def get_breakout_candidates(limit: int = 30):
    """과매도 돌파 조건식 후보와 현재 돌파 게이트 상태를 관측합니다."""
    try:
        from utils.auto_trade_engine import evaluate_gate_pack
        from utils.screener_targets import fetch_condition_target_items, parse_condition_names

        settings = None
        for db in get_db():
            settings = get_auto_trade_settings_row(db)
            break
        names = parse_condition_names(getattr(settings, "breakout_condition_names", None))
        if not names:
            return {"success": True, "items": [], "total": 0, "message": "돌파 조건식 미설정"}

        rows, errors = await fetch_condition_target_items(kiwoom_api, names, pause_sec=0.3)
        out = []
        for item in rows[:min(max(limit, 1), 50)]:
            code = item.get("stock_code")
            try:
                price = int(item.get("current_price") or 0)
            except (TypeError, ValueError):
                price = 0
            try:
                change_rate = float(item.get("change_rate")) if item.get("change_rate") is not None else None
            except (TypeError, ValueError):
                change_rate = None
            ctx = {}
            gate_ok, gate_reason = await evaluate_gate_pack(
                kiwoom_api,
                settings,
                "oversold_breakout",
                code,
                price,
                change_rate=change_rate,
                ctx=ctx,
                skip_time_check=True,
                update_soft_streak=False,
            )
            level = int(ctx.get("level_price") or 0)
            proximity = ((price / level - 1) * 100) if price and level else None
            out.append({
                **item,
                "source": "breakout",
                "gate_ok": gate_ok,
                "gate_reason": gate_reason,
                "gate_checks": ctx.get("gate_checks") or [],
                "level_kind": ctx.get("level_kind"),
                "level_price": level or None,
                "confirm_close": ctx.get("confirm_close"),
                "entry_confirm_mode": ctx.get("entry_confirm_mode"),
                "entry_hard_ok": ctx.get("entry_hard_ok"),
                "entry_soft_ok": ctx.get("entry_soft_ok"),
                "entry_soft_streak": ctx.get("entry_soft_streak"),
                "entry_soft_polls": ctx.get("entry_soft_polls"),
                "entry_hold_ok": ctx.get("entry_hold_ok"),
                "entry_hard_enabled": ctx.get("entry_hard_enabled"),
                "entry_soft_enabled": ctx.get("entry_soft_enabled"),
                "entry_hold_enabled": ctx.get("entry_hold_enabled"),
                "hold_structure_ok": ctx.get("hold_structure_ok"),
                "hold_rsi_ok": ctx.get("hold_rsi_ok"),
                "hold_bullish_ok": ctx.get("hold_bullish_ok"),
                "hold_rsi": ctx.get("hold_rsi"),
                "hold_rsi_prev": ctx.get("hold_rsi_prev"),
                "hold_rsi_before_prev": ctx.get("hold_rsi_before_prev"),
                "hold_rsi_cross": ctx.get("hold_rsi_cross"),
                "hold_armed": ctx.get("hold_armed"),
                "hold_breakout_low": ctx.get("hold_breakout_low"),
                "hold_wait_reason": ctx.get("hold_wait_reason"),
                "price_ok": ctx.get("price_ok"),
                "price_floor": ctx.get("price_floor"),
                "volume_ok": ctx.get("volume_ok"),
                "overheat_ok": ctx.get("overheat_ok"),
                "proximity_pct": round(proximity, 2) if proximity is not None else None,
                "volume_ratio": (
                    round(float(ctx["volume_ratio"]), 2)
                    if ctx.get("volume_ratio") is not None else None
                ),
            })
        log_activity(
            "SCANNER",
            f"돌파 후보 관측 — {len(out)}개 (조건식: {', '.join(names)})",
            "info",
        )
        return {
            "success": True,
            "items": out,
            "total": len(out),
            "condition_names": names,
            "errors": errors,
        }
    except Exception as e:
        logger.error(f"돌파 후보 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="돌파 후보 조회 중 오류가 발생했습니다.")


@app.get("/fractal/candidates")
async def get_fractal_candidates(limit: int = 20):
    """프랙탈 스캘핑 조건식 후보의 1분 게이트(정배열·눌림·프랙탈·재돌파)를 관측합니다."""
    try:
        from utils.ema_fractal import drop_forming_minute_bar, evaluate_fractal_setup
        from utils.screener_targets import fetch_condition_target_items, parse_condition_names

        settings = None
        for db in get_db():
            settings = get_auto_trade_settings_row(db)
            break
        names = parse_condition_names(getattr(settings, "fractal_condition_names", None))
        if not names:
            return {"success": True, "items": [], "total": 0, "message": "프랙탈 조건식 미설정"}

        rows, errors = await fetch_condition_target_items(kiwoom_api, names, pause_sec=0.3)
        out = []
        for item in rows[: min(max(int(limit or 20), 1), 30)]:
            code = item.get("stock_code")
            raw = await kiwoom_api.get_stock_chart_data(
                getattr(kiwoom_api, "normalize_stock_code", lambda c: c)(code),
                "1M",
                max_bars=130,
                allow_off_hours=True,
            )
            bars = drop_forming_minute_bar(raw or [])
            setup = evaluate_fractal_setup(
                bars,
                lookback=20,
                stop_ema_period=int(getattr(settings, "fractal_stop_ema", None) or 50),
                stop_ticks=int(getattr(settings, "fractal_stop_tick_buffer", None) or 1),
                rr=float(getattr(settings, "fractal_rr", None) or 1.5),
            )
            status = setup.get("status") or "wait"
            gate_ok = status == "pass"
            gate_reason = setup.get("reason") or ""
            checks = setup.get("checks") or {}
            out.append({
                **item,
                "source": "fractal",
                "gate_ok": gate_ok,
                "gate_reason": gate_reason,
                "fractal_status": status,
                "fractal_checks": checks,
                "stop_price": setup.get("stop_price"),
                "take_profit_price": setup.get("take_profit_price"),
                "ema20": checks.get("ema20"),
                "ema50": checks.get("ema50"),
                "ema100": checks.get("ema100"),
            })
            await asyncio.sleep(0.12)

        log_activity(
            "SCANNER",
            f"프랙탈 후보 관측 — {len(out)}개 (조건식: {', '.join(names)})",
            "info",
        )
        return {
            "success": True,
            "items": out,
            "total": len(out),
            "condition_names": names,
            "errors": errors,
        }
    except Exception as e:
        logger.error(f"프랙탈 후보 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="프랙탈 후보 조회 중 오류가 발생했습니다.")


@app.get("/ma1590/candidates", include_in_schema=False)
async def get_ma1590_candidates_alias():
    """Deprecated alias — use /ma1592/candidates."""
    return await get_ma1592_candidates()


class RwmManualRequest(BaseModel):
    action: str  # add | remove
    code: str


def _rwm_holdings_payload() -> List[Dict[str, Any]]:
    from utils.position_peak_since_buy import buy_time_utc_naive_to_kst
    from utils.rwm_bowl import REASON_KO, get_state_store

    store = get_state_store()
    out: List[Dict[str, Any]] = []
    mode = get_account_mode()
    for db in get_db():
        rows = (
            db.query(Position)
            .filter(Position.status == "HOLDING", Position.strategy_key == "rwm_bowl")
            .all()
        )
        for pos in rows:
            if getattr(pos, "account_mode", None) not in (None, mode):
                continue
            bt = buy_time_utc_naive_to_kst(pos.buy_time)
            pending = store.pending_exit(int(pos.id)) or {}
            hmode = (store.data.get("hold_mode") or {}).get(str(pos.id)) or {}
            out.append({
                "position_id": pos.id,
                "stock_code": pos.stock_code,
                "stock_name": pos.stock_name,
                "buy_price": pos.buy_price,
                "buy_quantity": pos.buy_quantity,
                "buy_date": bt.date().isoformat() if bt else None,
                "current_price": pos.current_price,
                "profit_loss_rate": pos.current_profit_loss_rate,
                "hard_price": pos.stop_loss_price,
                "pending_exit": pending.get("reason"),
                "pending_exit_ko": REASON_KO.get(pending.get("reason") or "", ""),
                "pending_exec_from": pending.get("exec_from"),
                "pending_intraday": bool(pending.get("intraday")),
                "surge_date": hmode.get("surge_date"),
                "exit_ma_n": hmode.get("exit_ma_n"),
                "exit_ma": hmode.get("exit_ma"),
            })
        break
    return out


def _rwm_today_preview(store) -> Dict[str, Any]:
    """오늘 장중 신호 예상 (날짜 지난 결과는 숨김)."""
    from utils.datetime_kst import now_kst

    pv = store.data.get("preview") or {}
    if pv.get("date") != now_kst().date().isoformat():
        return {}
    return {k: pv.get(k) for k in ("date", "slot", "at", "rows")}


@app.get("/rwm/candidates")
async def get_rwm_candidates():
    """RWM 밥그릇 — 감시(눌림 대기)·M 대기·바닥 후보 풀·보유·수동 종목 현황 (장후 배치 결과)."""
    try:
        from utils.rwm_bowl import REASON_KO, get_state_store, params_from_settings, parse_code_list

        settings = None
        for db in get_db():
            settings = get_auto_trade_settings_row(db)
            break
        p = params_from_settings(settings)
        store = get_state_store()
        store.load()
        watch = sorted(
            store.watch_rows().values(),
            key=lambda w: (str(w.get("valid_date") or ""), str(w.get("code") or "")),
            reverse=True,
        )
        watch_out = []
        for w in watch:
            sig = w.get("sig") or {}
            watch_out.append({
                **{k: v for k, v in w.items() if k != "sig"},
                "m_type": sig.get("m_type"),
                "macd_gc_date": sig.get("macd_gc_date"),
                "gap_pct": sig.get("gap_pct"),
                "ma60_slope_pct": sig.get("ma60_slope_pct"),
                "r_week_rsi": sig.get("r_week_rsi"),
                "rsi_d_at_r": sig.get("rsi_d_at_r"),
                "w_date": sig.get("w_date"),
                "w_count": sig.get("w_count"),
                "tv_ratio_5_60": sig.get("tv_ratio_5_60"),
                "reason_ko": REASON_KO.get(str(w.get("reason") or ""), w.get("reason")),
            })
        report = store.data.get("manual_report") or {}
        report_by_code = {r.get("code"): r for r in report.get("rows") or []}
        names = store.data.get("names") or {}
        manual = []
        for code in parse_code_list(getattr(settings, "rwm_manual_codes", None)):
            r = report_by_code.get(code) or {}
            manual.append({
                "code": code,
                "name": r.get("name") or names.get(code) or "",
                "reason": r.get("reason"),
                "reason_ko": r.get("reason_ko"),
                "line": r.get("line"),
                "ok": r.get("ok"),
                "bars": r.get("bars"),
                "checks": r.get("checks") or {},
                "gap_pct": r.get("gap_pct"),
                "rsi_w_min": r.get("rsi_w_min"),
                "judged_date": report.get("date") if r else None,
            })
        pool = sorted(
            (
                {
                    "code": code,
                    **{k: v for k, v in row.items() if k != "checks"},
                    **(row.get("checks") or {}),
                    "reason_ko": REASON_KO.get(str(row.get("reason") or ""), row.get("reason")),
                }
                for code, row in (store.data.get("r_pool") or {}).items()
            ),
            key=lambda r: (str(r.get("first_seen") or ""), r["code"]),
            reverse=True,
        )
        return {
            "enabled": bool(getattr(settings, "use_rwm_bowl", False)) if settings else False,
            "auto_trade_on": bool(getattr(settings, "is_enabled", False)) if settings else False,
            "condition_names": p.get("rwm_condition_names"),
            "pb_window": f"{p['pb_start']}~{p['pb_end']}",
            "max_manual_codes": int(p["max_manual_codes"]),
            "bowl_lookback": int(p["bowl_lookback"]),
            "max_new_per_day": int(p["max_new_per_day"]),
            "rsi_os_weekly": p["rsi_os_weekly"],
            "rsi_os_daily": p["rsi_os_daily"],
            "w_os": p["w_os"],
            "macd_fresh_days": int(p["macd_fresh_days"]),
            "liquidity_days": int(p["liquidity_days"]),
            "min_trading_value": int(p["min_trading_value"]),
            "preview": _rwm_today_preview(store),
            "surge_day_pct": p["surge_day_pct"],
            "surge_exit_hm": p["surge_exit_hm"],
            "reason_labels": REASON_KO,
            "last_batch": store.data.get("last_batch") or {},
            "watch": watch_out,
            "near": store.data.get("near") or [],
            "manual": manual,
            "pool": pool,
            "holdings": _rwm_holdings_payload(),
        }
    except Exception as e:
        logger.error(f"RWM 후보 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="RWM 후보 조회 실패")


@app.post("/rwm/manual")
async def update_rwm_manual(req: RwmManualRequest):
    """RWM 전용 수동 종목 추가/삭제 (rwm_manual_codes). 판정은 다음 장후 배치부터."""
    from managers.rwm_bowl_scheduler import rwm_bowl_scheduler
    from utils.rwm_bowl import DEFAULT_PARAMS as RWM_P, normalize_code, parse_code_list

    action = (req.action or "").strip().lower()
    code = normalize_code(req.code)
    if action not in ("add", "remove"):
        raise HTTPException(status_code=400, detail="action 은 add 또는 remove")
    if not code:
        raise HTTPException(status_code=400, detail="종목코드 형식 오류 (6자리)")
    name = ""
    if action == "add":
        name = await rwm_bowl_scheduler.resolve_name(code)
        if not name:
            raise HTTPException(status_code=400, detail=f"{code}: 종목명 조회 실패 — 코드를 확인하세요")
        if not KiwoomAPI._is_screener_stock(name, KiwoomAPI.classify_product_type(name)):
            raise HTTPException(
                status_code=400,
                detail=f"{name}({code}) 은 제외 종목입니다 (ETF·ETN·스팩·우선주·정리매매 등)",
            )
    for db in get_db():
        settings = get_auto_trade_settings_row(db)
        if not settings:
            raise HTTPException(status_code=400, detail="자동매매 설정 없음")
        codes = parse_code_list(getattr(settings, "rwm_manual_codes", None))
        cap = int(RWM_P.get("max_manual_codes") or 50)
        if action == "add":
            if code in codes:
                return {"codes": codes, "message": f"{name}({code}) 이미 등록됨"}
            if len(codes) >= cap:
                raise HTTPException(status_code=400, detail=f"RWM 수동 종목은 최대 {cap}개입니다")
            codes.append(code)
            msg = f"{name}({code}) 추가 — 다음 장후 배치(15:40)부터 판정"
        else:
            codes = [c for c in codes if c != code]
            msg = f"{code} 삭제"
        settings.rwm_manual_codes = ",".join(codes) or None
        settings.updated_at = datetime.utcnow()
        db.commit()
        log_activity("SYSTEM", f"RWM 수동 종목 {msg}", "info", stock_code=code)
        return {"codes": codes, "message": msg}
    raise HTTPException(status_code=500, detail="DB 없음")


@app.post("/rwm/batch/run")
async def run_rwm_batch():
    """RWM 장후 배치 수동 실행 (확정 일봉 기준 — 장중이면 전 거래일 기준)."""
    from managers.rwm_bowl_scheduler import rwm_bowl_scheduler

    result = await rwm_bowl_scheduler.run_batch(trigger="manual")
    if not result.get("ok"):
        raise HTTPException(status_code=409, detail=result.get("message") or "배치 실패")
    return result


# ───────────────────────── RSI 저점 매수사다리 (-5% 사다리) ─────────────────────────

class LadderPlanRequest(BaseModel):
    code: str
    name: Optional[str] = ""
    budget: int
    memo: Optional[str] = ""
    buy_now: bool = False
    profile: Dict[str, Any] = {}


class LadderUpdateRequest(BaseModel):
    budget: Optional[int] = None
    memo: Optional[str] = None
    name: Optional[str] = None
    profile: Optional[Dict[str, Any]] = None


class LadderToggleRequest(BaseModel):
    enabled: bool


class LadderSellRequest(BaseModel):
    mode: str = "half"


class LadderDecideRequest(BaseModel):
    action: str


class LadderSellLadderRequest(BaseModel):
    enabled: bool = True
    arm_pct: float = 0
    stop_loss_price: int = 0
    levels: List[Dict[str, Any]] = []


def _ladder_call(fn, *args, **kwargs):
    from managers.rsi_ladder_scheduler import LadderError

    try:
        return fn(*args, **kwargs)
    except LadderError as e:
        raise HTTPException(status_code=400, detail=str(e))


async def _ladder_acall(coro):
    from managers.rsi_ladder_scheduler import LadderError

    try:
        return await coro
    except LadderError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/ladder/state")
async def ladder_state(force: bool = False, plan_id: Optional[str] = None):
    """매수사다리 전체 상태 (계획 + 지표 스냅샷 + 이벤트)."""
    from utils.rsi_ladder import get_ladder_store

    if get_ladder_store().verify_disk_state():
        raise HTTPException(
            status_code=409,
            detail="매수사다리 상태 파일이 실행 중 변경되어 안전을 위해 화면·자동 감시를 중지했습니다. 감사 로그를 확인하세요.",
        )
    holdings = rsi_ladder_scheduler.reconcile()
    return await rsi_ladder_scheduler.state(force=force, plan_id=plan_id, holdings=holdings)


@app.post("/api/ladder/enabled")
async def ladder_toggle(req: LadderToggleRequest):
    on = rsi_ladder_scheduler.set_enabled(req.enabled)
    log_activity("SYSTEM", f"매수사다리 자동 감시 {'ON' if on else 'OFF'}", "info")
    return {"enabled": on}


@app.get("/api/ladder/preview")
async def ladder_preview_api(price: int, budget: int, step_pct: float = 5.0, max_steps: int = 10,
                             alloc_mode: str = "equal", alloc_ratio: float = 1.2,
                             first_boost: bool = False, first_boost_pct: float = 20.0):
    from utils.rsi_ladder import ladder_preview

    if price <= 0 or budget <= 0:
        raise HTTPException(status_code=400, detail="가격·예산을 입력하세요")
    mode = alloc_mode if alloc_mode in ("equal", "grow", "shrink") else "equal"
    return {"rows": ladder_preview(
        price, budget, step_pct, max(1, min(20, max_steps)), mode, alloc_ratio,
        first_boost, first_boost_pct,
    )}


@app.get("/api/ladder/quote/{code}")
async def ladder_quote(code: str):
    """새 계획 입력용 — 종목명·현재가·진입 조건 미리보기."""
    from utils.rwm_bowl import normalize_code

    c = normalize_code(code)
    if not c:
        raise HTTPException(status_code=400, detail="종목코드 형식 오류 (6자리)")
    name = await rsi_ladder_scheduler.resolve_name(c)
    probe = {"id": "_probe", "code": c, "status": "RSI_WAIT", "profile": {}}
    market = await rsi_ladder_scheduler._market_view(probe)
    return {"code": c, "name": name, "price": market.get("price"), "entry": market.get("entry"),
            "error": market.get("error")}


_stock_dir_cache: Dict[str, Any] = {"date": None, "rows": []}


def _stock_directory() -> List[Dict[str, Any]]:
    """최신 기본적분석 스냅샷 기준 전 종목 (코드·이름·시장·시총), 일자별 캐시."""
    from sqlalchemy import func
    from core.models import FundamentalSnapshot, get_db

    for db in get_db():
        latest = db.query(func.max(FundamentalSnapshot.as_of_date)).scalar()
        if latest is None:
            return []
        if _stock_dir_cache["date"] == latest:
            return _stock_dir_cache["rows"]
        rows = (
            db.query(FundamentalSnapshot.stock_code, FundamentalSnapshot.stock_name,
                     FundamentalSnapshot.market, FundamentalSnapshot.market_cap)
            .filter(FundamentalSnapshot.as_of_date == latest)
            .all()
        )
        out = [
            {"code": str(r[0]).strip(), "name": str(r[1] or "").strip(), "market": r[2] or "",
             "market_cap": r[3] or 0.0, "_key": str(r[1] or "").replace(" ", "").lower()}
            for r in rows if r[0]
        ]
        out.sort(key=lambda x: -x["market_cap"])
        _stock_dir_cache.update(date=latest, rows=out)
        return out
    return []


@app.get("/api/ladder/search")
async def ladder_search(q: str = "", limit: int = 15):
    """새 계획 입력용 — 종목명/코드 검색 (정확 > 앞부분 > 포함, 같은 순위는 시총순)."""
    key = (q or "").replace(" ", "").lower()
    if not key:
        return {"items": []}
    limit = max(1, min(int(limit or 15), 50))
    ranked = []
    for r in _stock_directory():
        if r["code"].startswith(key):
            rank = 0 if r["code"] == key else 1
        elif key in r["_key"]:
            rank = 0 if r["_key"] == key else (1 if r["_key"].startswith(key) else 2)
        else:
            continue
        ranked.append((rank, r))
    ranked.sort(key=lambda t: t[0])
    return {"items": [{k: v for k, v in r.items() if k != "_key"} for _, r in ranked[:limit]]}


@app.post("/api/ladder/plans")
async def ladder_create(req: LadderPlanRequest):
    res = await _ladder_acall(rsi_ladder_scheduler.create_plan(
        code=req.code, name=(req.name or "").strip(), budget=req.budget, profile=req.profile,
        memo=req.memo or "", buy_now=req.buy_now,
    ))
    log_activity("SYSTEM", f"매수사다리 계획 생성 {res['plan']['name']}({res['plan']['code']})", "info",
                 stock_code=res["plan"]["code"])
    return res


@app.patch("/api/ladder/plans/{plan_id}")
async def ladder_update(plan_id: str, req: LadderUpdateRequest):
    plan = _ladder_call(rsi_ladder_scheduler.update_plan, plan_id,
                        budget=req.budget, memo=req.memo, profile=req.profile, name=req.name)
    log_activity("SYSTEM", f"매수사다리 설정 변경 {plan['name']}({plan['code']})", "info",
                 stock_code=plan["code"])
    return plan


@app.delete("/api/ladder/plans/{plan_id}")
async def ladder_delete(plan_id: str):
    _ladder_call(rsi_ladder_scheduler.delete, plan_id)
    return {"ok": True}


@app.post("/api/ladder/plans/{plan_id}/sell-decide")
async def ladder_sell_decide(plan_id: str, req: LadderDecideRequest):
    """익절 유예 중 바로 익절(go) 또는 이번 익절 취소(cancel)."""
    return _ladder_call(rsi_ladder_scheduler.decide_sell, plan_id, req.action)


@app.put("/api/ladder/plans/{plan_id}/sell-ladder")
async def ladder_set_sell_ladder(plan_id: str, req: LadderSellLadderRequest):
    """매도사다리(가격 도달 / 이평선 이탈) 등록·해제."""
    plan = _ladder_call(rsi_ladder_scheduler.set_sell_ladder, plan_id, req.model_dump())
    log_activity("SYSTEM", f"매도사다리 {'등록' if plan['sell_ladder']['enabled'] else '해제'} "
                 f"{plan.get('name')}({plan['code']})", "info", stock_code=plan["code"])
    return {"plan_id": plan_id, "sell_ladder": plan["sell_ladder"]}


@app.post("/api/ladder/plans/{plan_id}/{action}")
async def ladder_action(plan_id: str, action: str, req: Optional[LadderSellRequest] = None):
    if action == "pause":
        return _ladder_call(rsi_ladder_scheduler.pause, plan_id)
    if action == "resume":
        return _ladder_call(rsi_ladder_scheduler.resume, plan_id)
    if action in ("clear-buy-block", "clear_buy_block"):
        return _ladder_call(rsi_ladder_scheduler.clear_buy_block, plan_id)
    if action == "finish":
        return _ladder_call(rsi_ladder_scheduler.finish, plan_id)
    if action == "buy":
        return await _ladder_acall(rsi_ladder_scheduler.manual_buy(plan_id))
    if action == "sell":
        return await _ladder_acall(rsi_ladder_scheduler.manual_sell(plan_id, (req.mode if req else "half")))
    raise HTTPException(status_code=404, detail="알 수 없는 동작")


@app.post("/api/ladder/judge")
async def ladder_judge(dry_run: bool = True):
    """15:05 판정 수동 실행. dry_run=true(기본)는 결과만 보고 주문·기록 없음."""
    from utils.market_hours import is_krx_session

    if not dry_run and not is_krx_session():
        raise HTTPException(status_code=400, detail="실제 판정은 정규장에만 실행할 수 있습니다 (미리보기는 가능)")
    return await rsi_ladder_scheduler.run_judge(trigger="manual", dry_run=dry_run)


@app.get("/ma1592/candidates")
async def get_ma1592_candidates():
    """15/92(1592매매) 장부 후보 + 조건식 편입(미장부) 관측.

    장부 종목에는 편입 시점 EMA15/92 스냅샷과 현재 게이트 상태를 함께 반환한다.
    """
    try:
        from utils.ma1592 import (
            enrich_ma1592_display_row,
            fetch_live_universe_metrics,
            get_universe_store,
            maintain_ma1592_universe,
            params_from_settings,
            preview_entry_gate_status,
            preview_price_lead_status,
            sync_universe_from_condition_async,
        )
        from utils.screener_targets import fetch_condition_target_items, parse_condition_names

        settings = None
        for db in get_db():
            settings = get_auto_trade_settings_row(db)
            break

        names = parse_condition_names(
            getattr(settings, "ma1592_condition_names", None) if settings else None
        )
        if not names:
            try:
                names = list(getattr(Config, "TELEGRAM_ALERT_CONDITION_NAMES", None) or [])
            except Exception:
                names = []
        if not names:
            names = [Config.MA1592_DEFAULT_CONDITION_NAME]

        store = get_universe_store()
        store.load()
        ma_params = params_from_settings(settings)
        store.expire_stale(params=ma_params)
        chart_ttl = float(getattr(Config, "MA1592_CHART_CACHE_TTL", 60) or 60)

        condition_rows, cond_errors = await fetch_condition_target_items(
            kiwoom_api, names, pause_sec=0.2,
        )
        present: Dict[str, Dict[str, Any]] = {}
        for it in condition_rows or []:
            code = str(it.get("stock_code") or "").replace("A", "").zfill(6)
            if not code or code == "000000":
                continue
            present[code] = {
                "stock_name": it.get("stock_name") or code,
                "current_price": it.get("current_price"),
            }
        if present:
            await sync_universe_from_condition_async(
                kiwoom_api,
                present,
                source="condition",
                params=ma_params,
                store=store,
                cache_ttl_sec=chart_ttl,
            )

        maint = await maintain_ma1592_universe(
            kiwoom_api, params=ma_params, store=store, cache_ttl_sec=chart_ttl,
        )
        purged = maint.get("purged") or []
        if purged:
            logger.info(f"MA1592 추세전환 장부 정리: {', '.join(purged)}")

        state_label = {
            "GC_WATCH": "조건관찰",
            "WAIT_HOLD": "15선대기",
            "MANAGE_FULL": "전량보유",
            "MANAGE_HALF": "반익절",
        }

        def _ledger_entry_ts(value: Optional[str]) -> float:
            if not value:
                return 0.0
            try:
                s = str(value).strip().replace("Z", "+00:00")
                return datetime.fromisoformat(s).timestamp()
            except Exception:
                return 0.0

        def _ledger_at_api(value: Optional[str]) -> Optional[str]:
            """장부 편입 ISO(naive UTC) → API ISO(Z). 프론트는 KST로 표시."""
            if not value:
                return None
            s = str(value).strip()
            try:
                dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            except Exception:
                return s
            return utc_naive_to_api_iso(dt)

        ledger_codes = {str(r.stock_code or "").replace("A", "").zfill(6) for r in store.all_rows()}

        def _gate_fields(close_px, ma15_val, ma92_val):
            if close_px and ma15_val and ma92_val:
                gate = preview_entry_gate_status(
                    float(close_px), float(ma15_val), float(ma92_val), params=ma_params,
                )
                return {
                    "gate_ok": gate.get("gate_ok"),
                    "gate_reason": gate.get("gate_reason"),
                    "reason_code": gate.get("reason_code"),
                    "ema_gap_pct": gate.get("ema_gap_pct"),
                    "price_vs_ma15_pct": gate.get("price_vs_ma15_pct"),
                    "price_vs_ma92_pct": gate.get("price_vs_ma92_pct"),
                    "ema15_above_ema92": gate.get("ema15_above_ema92"),
                }
            return {
                "gate_ok": None,
                "gate_reason": None,
                "reason_code": None,
                "ema_gap_pct": None,
                "price_vs_ma15_pct": None,
                "price_vs_ma92_pct": None,
                "ema15_above_ema92": None,
            }

        async def _row_payload(row):
            code = str(row.stock_code or "").replace("A", "").zfill(6)
            if not code or code == "000000":
                return None
            cond_px = None
            try:
                cond_px = int((present.get(code) or {}).get("current_price") or 0) or None
            except (TypeError, ValueError):
                cond_px = None
            try:
                disp = await enrich_ma1592_display_row(
                    kiwoom_api,
                    row,
                    params=ma_params,
                    chart_ttl_sec=chart_ttl,
                    condition_price=cond_px,
                )
                if disp.get("metrics_updated"):
                    store.upsert(row)
            except Exception as e:
                logger.debug(f"MA1592 후보 표시 보강 실패 {code}: {e}")
                disp = {
                    "ma15": float(row.ma15) if row.ma15 else None,
                    "ma92": float(row.ma92) if row.ma92 else None,
                    "prev_high": int(row.prev_high) if row.prev_high else None,
                    "current_price": None,
                }
            ma15 = disp.get("ma15")
            ma92 = disp.get("ma92")
            prev_high = disp.get("prev_high")
            current_price = disp.get("current_price")
            in_ma15 = float(row.in_ma15) if row.in_ma15 else None
            in_ma92 = float(row.in_ma92) if row.in_ma92 else None
            close_for_gate = current_price or disp.get("bar_close")
            ledger_at = _ledger_at_api(row.in_at or row.gc_at or None)
            payload = {
                "stock_code": code,
                "stock_name": row.stock_name or code,
                "source": "ma1592",
                "condition_name": names[0] if names else Config.MA1592_DEFAULT_CONDITION_NAME,
                "state": row.state,
                "state_label": state_label.get(row.state, row.state),
                "ledger_at": ledger_at,
                "in_at": ledger_at,
                "in_price": row.in_price or row.gc_price or None,
                "in_ma15": round(in_ma15, 2) if in_ma15 else None,
                "in_ma92": round(in_ma92, 2) if in_ma92 else None,
                "gc_at": _ledger_at_api(row.gc_at),
                "gc_date": row.gc_date,
                "gc_price": row.gc_price or None,
                "current_price": current_price,
                "ma15": round(ma15, 2) if ma15 else None,
                "ma92": round(ma92, 2) if ma92 else None,
                "prev_high": prev_high or None,
                "hold_ok_bars": int(row.hold_ok_bars or 0),
                "bars_since_gc": int(row.bars_since_gc or 0),
                "expire_date": row.expire_date or None,
                "tp1_filled": bool(row.tp1_filled),
                "entry_price": row.entry_price or None,
                "tp1_price": row.tp1_price or None,
                "universe_source": row.source,
                "condition_present": code in present,
            }
            payload.update(_gate_fields(close_for_gate, ma15, ma92))
            return payload

        async def _watch_payload(code: str, meta: Dict[str, Any]):
            if code in ledger_codes:
                return None
            name = str(meta.get("stock_name") or code)
            try:
                price = int(meta.get("current_price") or 0)
            except (TypeError, ValueError):
                price = 0
            live = await fetch_live_universe_metrics(
                kiwoom_api, code, params=ma_params, cache_ttl_sec=chart_ttl,
            )
            ma15 = live.get("ma15")
            ma92 = live.get("ma92")
            if not price:
                price = int(live.get("bar_close") or 0) or None
            close_for_gate = price or live.get("bar_close")
            payload = {
                "stock_code": code,
                "stock_name": name,
                "source": "ma1592_watch",
                "state": "CONDITION_ONLY",
                "state_label": "조건편입(미장부)",
                "current_price": price or None,
                "ma15": round(ma15, 2) if ma15 else None,
                "ma92": round(ma92, 2) if ma92 else None,
                "in_ma15": None,
                "in_ma92": None,
                "condition_present": True,
            }
            payload.update(_gate_fields(close_for_gate, ma15, ma92))
            return payload

        rows = store.all_rows()
        payloads = await asyncio.gather(*(_row_payload(row) for row in rows))
        out = [p for p in payloads if p]

        watch_codes = [c for c in present.keys() if c not in ledger_codes]
        watch_payloads = await asyncio.gather(
            *(_watch_payload(c, present[c]) for c in watch_codes)
        )
        watch = [p for p in watch_payloads if p]

        # 장부 편입 시각 최신순 (검증·모니터링용)
        out.sort(
            key=lambda r: _ledger_entry_ts(
                r.get("ledger_at") or r.get("in_at") or r.get("gc_at"),
            ),
            reverse=True,
        )
        watch.sort(key=lambda r: (0 if r.get("gate_ok") else 1, r.get("stock_code") or ""))

        l3_count = sum(1 for r in out if r.get("state") in ("GC_WATCH", "WAIT_HOLD"))
        log_activity(
            "SCANNER",
            f"MA1592 장부 후보 — {len(out)}개 (L3 {l3_count} · 조건편입 {len(present)} · 미장부 {len(watch)})",
            "info",
        )
        return {
            "success": True,
            "items": out,
            "watch": watch,
            "total": len(out),
            "watch_count": len(watch),
            "condition_present_count": len(present),
            "l3_count": l3_count,
            "condition_names": names,
            "condition_errors": cond_errors,
            "use_ma1592": bool(getattr(settings, "use_ma1592", False)) if settings else False,
            "message": None if (out or watch) else "장부·조건식에 종목이 없습니다. (1592매매 편입 시 스티키 등록)",
        }
    except Exception as e:
        logger.error(f"MA1592 후보 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="MA1592 후보 조회 중 오류가 발생했습니다.")


class JonggaPickRequest(BaseModel):
    stock_code: str


@app.get("/jongga/candidates")
async def get_jongga_candidates(rebuild: bool = False):
    """종가배팅 당일 후보(최강 테마) 조회. rebuild=1이면 거래대금순·테마 재집계."""
    try:
        from utils.jongga_engine import (
            attach_market_caps,
            build_session_payload_async,
            save_jongga_state,
            today_state_or_empty,
        )
        from utils.theme_map_store import get_latest_map_by_codes

        settings = None
        for db in get_db():
            settings = get_auto_trade_settings_row(db)
            break
        st = today_state_or_empty()
        if rebuild or not (st.get("candidates") or []):
            prev = dict(st)
            try:
                limit = max(1, int(getattr(settings, "jongga_rank_limit", None) or 50))
            except (TypeError, ValueError):
                limit = 50
            res = await kiwoom_api.get_volume_rank(
                market="000", sort_tp="3", limit=limit, screener_filters=True,
            )
            if not res.get("success"):
                return {
                    "success": False,
                    "error": res.get("error") or "거래대금순 조회 실패",
                    "items": [],
                    "state": st,
                }
            items = (res.get("items") or [])[:limit]
            codes = [
                kiwoom_api.normalize_stock_code(it.get("stock_code", ""))
                for it in items if it.get("stock_code")
            ]
            theme_map = {}
            for db in get_db():
                theme_map = get_latest_map_by_codes(codes, session=db) or {}
                break
            # ka10030에 고가 없음 → 최강테마 후보만 일봉으로 눌림 산출
            st = await build_session_payload_async(
                kiwoom_api,
                items=items,
                theme_map=theme_map,
                w_pullback=float(getattr(settings, "jongga_w_pullback", 1.0) or 1.0),
                w_amount=float(getattr(settings, "jongga_w_amount", 1.0) or 1.0),
                w_change=float(getattr(settings, "jongga_w_change", 1.0) or 1.0),
            )
            # 기존 pick 상태 유지
            if prev.get("biz_date") == st.get("biz_date"):
                st["picked_code"] = prev.get("picked_code")
                st["auto_fired"] = prev.get("auto_fired")
                if prev.get("status") in ("picked", "auto", "done"):
                    st["status"] = prev.get("status")
            save_jongga_state(st)

        # 캐시 상태에도 시총 보강 (마트 조회는 가벼움)
        cands = st.get("candidates") or []
        if cands and any(c.get("market_cap") is None for c in cands):
            attach_market_caps(cands)
            auto = st.get("auto_pick")
            if auto:
                for c in cands:
                    if str(c.get("stock_code")) == str(auto.get("stock_code")):
                        if c.get("market_cap") is not None:
                            auto["market_cap"] = c["market_cap"]
                        break

        return {
            "success": True,
            "items": st.get("candidates") or [],
            "total": len(st.get("candidates") or []),
            "strongest_theme": st.get("strongest_theme"),
            "theme_rank": st.get("theme_rank") or [],
            "auto_pick": st.get("auto_pick"),
            "picked_code": st.get("picked_code"),
            "status": st.get("status"),
            "use_jongga": bool(getattr(settings, "use_jongga", False)),
            "score_weights": {
                "pullback": float(getattr(settings, "jongga_w_pullback", 1.0) or 1.0),
                "amount": float(getattr(settings, "jongga_w_amount", 1.0) or 1.0),
                "change": float(getattr(settings, "jongga_w_change", 1.0) or 1.0),
            },
            "score_hint": (
                "눌림 = 당일 15분봉 고가 대비 하락률. "
                "스코어 = min-max(눌림·대금·등락) 가중합."
            ),
            "pick_window": {
                "start": getattr(settings, "jongga_trade_start_time", None) or "14:30",
                "end": getattr(settings, "jongga_pick_end_time", None) or "14:40",
            },
        }
    except Exception as e:
        logger.error(f"종가배팅 후보 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="종가배팅 후보 조회 중 오류가 발생했습니다.")


@app.post("/jongga/pick")
async def pick_jongga_candidate(body: JonggaPickRequest):
    """대시보드에서 종가배팅 후보 1종 선택 → 매수 신호 생성."""
    try:
        from managers.signal_manager import SignalType, signal_manager
        from utils.auto_trade_engine import allows_strategy_new_buy, is_strategy_slot_available
        from utils.jongga_engine import (
            GATE_PACK,
            STRATEGY_KEY,
            find_candidate,
            save_jongga_state,
            today_state_or_empty,
        )

        settings = None
        for db in get_db():
            settings = get_auto_trade_settings_row(db)
            break
        if not settings or not getattr(settings, "use_jongga", False):
            raise HTTPException(status_code=400, detail="종가배팅이 비활성입니다.")

        allowed, reason = allows_strategy_new_buy(settings, STRATEGY_KEY)
        if not allowed:
            raise HTTPException(status_code=400, detail=reason or "종가배팅 시간 외")

        st = today_state_or_empty()
        if st.get("picked_code") or st.get("auto_fired"):
            raise HTTPException(status_code=400, detail="이미 종목이 선택되었거나 자동매수가 진행됐습니다.")

        code = kiwoom_api.normalize_stock_code(body.stock_code or "")
        cand = find_candidate(st, code)
        if not cand:
            raise HTTPException(status_code=404, detail="당일 종가배팅 후보에 없는 종목입니다.")

        for db in get_db():
            if not is_strategy_slot_available(settings, db, STRATEGY_KEY, for_new_signal=True):
                raise HTTPException(status_code=400, detail="종가배팅 슬롯이 없습니다.")
            break

        try:
            price = int(cand.get("current_price") or 0)
        except (TypeError, ValueError):
            price = 0
        if price <= 0:
            price = await kiwoom_api.get_current_price(code) or 0
        if not price:
            raise HTTPException(status_code=400, detail="현재가를 조회할 수 없습니다.")

        name = cand.get("stock_name") or code
        from utils.jongga_engine import ensure_leg_state, mark_leg, pig_split_enabled

        split_on = pig_split_enabled(settings)
        from managers.auto_trade_scanner import AUTO_TRADE_CONDITION_ID
        ok, msg = await signal_manager.create_signal_detail(
            condition_id=AUTO_TRADE_CONDITION_ID,
            stock_code=code,
            stock_name=name,
            signal_type=SignalType.STRATEGY,
            additional_data={
                "current_price": int(price),
                "change_rate": cand.get("change_rate"),
                "source": STRATEGY_KEY,
                "strategy": STRATEGY_KEY,
                "gate_pack": GATE_PACK,
                "theme": cand.get("theme"),
                "pullback_pct": cand.get("pullback_pct"),
                "trade_amount": cand.get("trade_amount"),
                "score": cand.get("score"),
                "jongga_mode": "user_pick",
                "entry_leg": 1,
                "jongga_entry_leg": 1,
                "jongga_pig_split": split_on,
                "order_ready": True,
            },
        )
        if not ok:
            raise HTTPException(status_code=400, detail=msg or "신호 생성 실패")

        st["picked_code"] = code
        st["status"] = "leg1" if split_on else "picked"
        ensure_leg_state(st)
        mark_leg(st, 1, done=True, reason="user_pick")
        save_jongga_state(st)
        log_activity(
            "BUY",
            f"종가배팅 사용자 선택: {name}({code}) 테마={cand.get('theme')}",
            "info",
            stock_code=code,
        )
        return {"success": True, "stock_code": code, "stock_name": name, "message": msg}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"종가배팅 선택 오류: {e}")
        raise HTTPException(status_code=500, detail="종가배팅 선택 중 오류가 발생했습니다.")


# ===== 급등 종목 조회 API =====

@app.get("/stocks/surge")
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

@app.post("/positions/{position_id}/manual-sell")
async def manual_sell_position(position_id: int, sell_price: int = 0):
    """수동 강제 청산 (전량 시장가). sell_price는 호환용이며 실제로는 시장가 주문."""
    try:
        result = await stop_loss_manager.execute_manual_liquidation(position_id)
        if not result.get("success"):
            raise HTTPException(status_code=400, detail=result.get("error") or "매도 주문 실패")
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"수동 매도 주문 오류: {e}")
        raise HTTPException(status_code=500, detail="수동 매도 주문 중 오류가 발생했습니다.")


@app.post("/positions/{position_id}/manual-avg-down")
async def manual_avg_down_position(position_id: int):
    """보유 포지션 수동 물타기 (포지션당 1회)."""
    try:
        result = await buy_order_executor.execute_manual_avg_down(position_id)
        if not result.get("success"):
            raise HTTPException(status_code=400, detail=result.get("error") or "물타기 주문 실패")
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"수동 물타기 주문 오류: {e}")
        raise HTTPException(status_code=500, detail="수동 물타기 주문 중 오류가 발생했습니다.")
