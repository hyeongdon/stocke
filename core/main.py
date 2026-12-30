from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.sessions import SessionMiddleware
from contextlib import asynccontextmanager
import os
import asyncio
from typing import List
import logging
from logging.handlers import RotatingFileHandler
from datetime import datetime
from urllib.parse import quote

import warnings

# pandas와 ta 라이브러리의 FutureWarning 억제
warnings.filterwarnings('ignore', category=FutureWarning, module='ta')
warnings.filterwarnings('ignore', category=FutureWarning, module='pandas')

# DB 연동
from core.models import get_db, get_auto_trade_settings_row
from managers.condition_monitor import condition_monitor
from core.config import Config

# 개선된 모듈들 import
from managers.buy_order_executor import buy_order_executor
from managers.stop_loss_manager import stop_loss_manager
from managers.auto_trade_scanner import auto_trade_scanner
from managers.cleanup_scheduler import cleanup_scheduler
from managers.investor_flow_scheduler import investor_flow_scheduler
from managers.ma1592_universe_scheduler import ma1592_universe_scheduler
from managers.rwm_bowl_scheduler import rwm_bowl_scheduler
from managers.rsi_ladder_scheduler import rsi_ladder_scheduler
from managers.market_open_scheduler import market_open_scheduler, should_auto_start_now
from utils.auto_trade_engine import auto_trade_engines_allowed
from utils.market_hours import is_stop_loss_monitoring_session, stop_loss_monitoring_window_str
from utils.auto_trade_activity_log import log_activity
from utils.log_cleanup import cap_oversized_log
from utils.web_auth import (
    is_public_path,
    mark_session_login,
    session_max_age_seconds,
    session_username,
    trusted_device_username,
    TRUSTED_DEVICE_COOKIE,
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

from core.app_context import (  # noqa: E402  로깅 설정 이후에 KiwoomAPI 를 생성
    _schedule_stop_loss_monitoring,
    apply_auto_trade_state,
    kiwoom_api,
    static_dir,
)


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

    try:
        if Config.OPS_WATCHDOG_ENABLED:
            from managers.ops_watchdog import ops_watchdog

            await ops_watchdog.start_scheduler()
    except Exception as e:
        logger.error(f"🛠 [STARTUP] Ops 워치독 시작 실패: {e}")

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

    try:
        from managers.ops_watchdog import ops_watchdog

        await ops_watchdog.stop_scheduler()
    except Exception as e:
        logger.error(f"🛠 [SHUTDOWN] Ops 워치독 종료 실패: {e}")
    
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
app.add_middleware(GZipMiddleware, minimum_size=500)

from core.routers import (  # noqa: E402
    conditions,
    trading,
    account,
    watchlist,
    fundamentals,
    strategies,
    pages,
    auth,
    verification,
    telegram,
    system,
    signals,
    analysis,
    recent_pages,
    theme_map,
    indicators,
    stocks,
    engines,
    realtime_candles,
    charts,
    widget,
    positions,
    candidates,
    rwm,
    ladder,
    ops,
)

for _router_module in (
    conditions,
    trading,
    account,
    watchlist,
    fundamentals,
    strategies,
    pages,
    auth,
    verification,
    telegram,
    system,
    signals,
    analysis,
    recent_pages,
    theme_map,
    indicators,
    stocks,
    engines,
    realtime_candles,
    charts,
    widget,
    positions,
    candidates,
    rwm,
    ladder,
    ops,
):
    app.include_router(_router_module.router)
