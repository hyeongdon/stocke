"""대시보드 설정 기반 자동매매 스캐너 (KIS 스타일).

관심종목 + 스크리너(거래량/대금 상위) 후보를 주기적으로 점검하고,
매수 조건을 만족하면 PendingBuySignal을 생성한다.
조건식(CNSRREQ) 주기 검색과는 별개이며, 자동매매 ON일 때만 동작한다.
"""
import asyncio
import logging
import os
import time
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple

from sqlalchemy.orm import Session

from api.kiwoom_api import KiwoomAPI
from core.config import Config
from core.models import (
    AutoTradeSettings,
    PendingBuySignal,
    Position,
    PositionBuyFill,
    SellOrder,
    get_db,
)
from managers.signal_manager import SignalType, signal_manager
from utils.auto_trade_engine import (
    allows_strategy_new_buy,
    auto_trade_engines_allowed,
    buy_price_skip_reason,
    check_daily_limits,
    check_entry_gate,
    disable_auto_trade,
    evaluate_gate_pack,
    get_auto_trade_settings_sync,
    has_buy_conditions,
    new_buy_block_reason,
    passes_buy_price_conditions,
)
from utils.auto_trade_activity_log import log_activity
from utils.market_hours import linked_trading_session_window_str
from utils.datetime_kst import kst_day_start_utc_naive, now_kst, utc_now_naive
from utils import engine_heartbeat

from managers.scanner_helpers import (  # noqa: F401 — 하위 호환 re-export
    AUTO_TRADE_CONDITION_ID,
    _DISPARITY_LOG_CONCURRENCY,
    _SCAN_STAT_LABELS,
    _STRATEGY_SUMMARY_LABELS,
    _STRATEGY_SUMMARY_ORDER,
    _THROTTLE_REASONS,
    _count_targets_by_strategy,
    _format_pool_brief,
    _format_scan_summary,
    _format_strategy_scan_line,
    _log_ma1592_scan_heartbeat,
    _scan_throttle_from_limiter,
    _target_strategy_key,
    compute_scan_throttle_sec,
    effective_legacy_scan_limit,
)
from managers.scanner_targets import ScanTargetsMixin
from managers.scanner_evaluate import ScanEvaluateMixin
from managers.scanner_jongga import JonggaScanMixin
from managers.scanner_adds import ScaleAddsMixin

logger = logging.getLogger(__name__)


class AutoTradeScanner(ScanTargetsMixin, ScanEvaluateMixin, JonggaScanMixin, ScaleAddsMixin):
    def __init__(self):
        self.kiwoom_api = KiwoomAPI()
        self.is_running = False
        self.scan_interval = 60  # 기본 1분 — 설정 scan_interval_sec 로 덮어씀
        self._task: Optional[asyncio.Task] = None
        self.last_scan_at: Optional[datetime] = None
        self.last_scan_created = 0
        self.last_scan_targets = 0
        self.last_scan_by_strategy: Dict[str, Dict] = {}
        # 진행 중 스캔 부하 메트릭 (activity-log / 대시보드)
        self._scan_progress: Optional[Dict] = None
        self._last_scan_duration_sec: Optional[float] = None

    def _effective_scan_interval(self, settings: Optional[AutoTradeSettings] = None) -> int:
        settings = settings or self._load_settings()
        try:
            sec = int(getattr(settings, "scan_interval_sec", None) or self.scan_interval or 60)
        except (TypeError, ValueError):
            sec = 60
        return max(15, min(600, sec))

    async def start(self):
        if self.is_running:
            return
        self.is_running = True
        self._task = asyncio.create_task(self._loop())
        interval = self._effective_scan_interval()
        self.scan_interval = interval
        logger.info(f"📈 [AUTO_SCANNER] 자동매매 스캐너 시작 ({interval}초 주기)")
        log_activity("SCANNER", f"종목 스캐너 시작 ({interval}초 주기)", "info")

    async def stop(self):
        self.is_running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            finally:
                self._task = None
        logger.info("📈 [AUTO_SCANNER] 자동매매 스캐너 중지")
        log_activity("SCANNER", "종목 스캐너 중지", "warn")

    def is_session_active(self) -> bool:
        """장중 엔진 세션에서 실제 스캔 중인지 (루프 태스크 생존과 별개)."""
        if not self.is_running:
            return False
        settings = self._load_settings()
        if not settings or not settings.is_enabled:
            return False
        allowed, _ = auto_trade_engines_allowed()
        return allowed

    def _begin_scan_progress(self, settings: AutoTradeSettings) -> None:
        gate_pause = _scan_throttle_from_limiter(settings)
        self._scan_progress = {
            "active": True,
            "phase": "start",
            "started_at": now_kst().isoformat(),
            "started_mono": time.monotonic(),
            "targets_total": 0,
            "scanned": 0,
            "created": 0,
            "remaining": 0,
            "current_code": None,
            "current_name": None,
            "targets_by": {},
            "gate_pause_sec": gate_pause,
            "eta_sec": None,
        }

    def _update_scan_progress(self, **kwargs) -> None:
        prog = self._scan_progress
        if not prog:
            return
        prog.update(kwargs)
        engine_heartbeat.beat(engine_heartbeat.SCANNER, "스캔중")
        total = int(prog.get("targets_total") or 0)
        scanned = int(prog.get("scanned") or 0)
        remaining = max(0, total - scanned)
        prog["remaining"] = remaining
        pause = float(prog.get("gate_pause_sec") or 0)
        # 게이트 스로틀 기준 대략 ETA (API 대기 제외)
        prog["eta_sec"] = round(remaining * pause, 0) if pause > 0 and remaining else 0
        started = prog.get("started_mono")
        if started is not None:
            prog["elapsed_sec"] = round(time.monotonic() - float(started), 1)

    def _end_scan_progress(self) -> None:
        prog = self._scan_progress
        if prog and prog.get("started_mono") is not None:
            self._last_scan_duration_sec = round(
                time.monotonic() - float(prog["started_mono"]), 1
            )
        self._scan_progress = None

    def get_scan_load(self) -> Dict:
        """스캔 부하 스냅샷 — 진행 중이면 실시간, 아니면 직전 스캔."""
        prog = self._scan_progress
        if prog and prog.get("active"):
            self._update_scan_progress()  # elapsed 갱신
            load = {
                "in_progress": True,
                "phase": prog.get("phase"),
                "targets_total": int(prog.get("targets_total") or 0),
                "scanned": int(prog.get("scanned") or 0),
                "created": int(prog.get("created") or 0),
                "remaining": int(prog.get("remaining") or 0),
                "current_code": prog.get("current_code"),
                "current_name": prog.get("current_name"),
                "targets_by": dict(prog.get("targets_by") or {}),
                "gate_pause_sec": prog.get("gate_pause_sec"),
                "elapsed_sec": prog.get("elapsed_sec"),
                "eta_sec": prog.get("eta_sec"),
                "started_at": prog.get("started_at"),
            }
        else:
            load = {
                "in_progress": False,
                "phase": None,
                "targets_total": int(self.last_scan_targets or 0),
                "scanned": int(self.last_scan_targets or 0),
                "created": int(self.last_scan_created or 0),
                "remaining": 0,
                "current_code": None,
                "current_name": None,
                "targets_by": {
                    k: int((v or {}).get("targets") or 0)
                    for k, v in (self.last_scan_by_strategy or {}).items()
                },
                "gate_pause_sec": None,
                "elapsed_sec": None,
                "eta_sec": 0,
                "started_at": None,
            }
        load["last_scan_duration_sec"] = self._last_scan_duration_sec
        load["last_scan_targets"] = self.last_scan_targets
        return load

    def get_status(self) -> Dict:
        active = self.is_session_active()
        settings = get_auto_trade_settings_sync()
        window = linked_trading_session_window_str(settings) if settings else None
        interval = self._effective_scan_interval(settings)
        return {
            "is_running": self.is_running,
            "is_active": active,
            "session_window": window,
            "trade_start_time": settings.trade_start_time if settings else None,
            "trade_end_time": settings.trade_end_time if settings else None,
            "last_scan_at": (
                self.last_scan_at if isinstance(self.last_scan_at, str) else self.last_scan_at.isoformat() 
            )
            if self.last_scan_at
            else None, 
            "last_scan_targets": self.last_scan_targets,
            "last_scan_created": self.last_scan_created,
            "last_scan_by_strategy": self.last_scan_by_strategy,
            "scan_interval_sec": interval,
            "scan_load": self.get_scan_load(),
        }

    async def _loop(self):
        try:
            while self.is_running:
                engine_heartbeat.beat(engine_heartbeat.SCANNER)
                settings = self._load_settings()
                interval = self._effective_scan_interval(settings)
                self.scan_interval = interval
                if settings and settings.is_enabled:
                    allowed, off_reason = auto_trade_engines_allowed()
                    if not allowed:
                        msg = f"{off_reason} — 스캔 건너뜀"
                        logger.info(f"📈 [AUTO_SCANNER] {msg}")
                        log_activity("SCANNER", msg, "warn")
                        engine_heartbeat.beat(engine_heartbeat.SCANNER, "대기")
                    else:
                        try:
                            created, targets = await self._scan_once(settings)
                            self.last_scan_at = now_kst()
                            self.last_scan_created = created
                            self.last_scan_targets = targets
                            # last_scan_by_strategy는 _scan_once_inner에서 갱신
                            engine_heartbeat.beat(engine_heartbeat.SCANNER, "스캔")
                        except Exception as e:
                            logger.error(f"📈 [AUTO_SCANNER] 스캔 오류: {e}")
                            engine_heartbeat.beat(engine_heartbeat.SCANNER, "스캔오류")
                else:
                    logger.debug("📈 [AUTO_SCANNER] 자동매매 OFF — 스캔 건너뜀")
                    engine_heartbeat.beat(engine_heartbeat.SCANNER, "OFF")
                await asyncio.sleep(interval)
        except asyncio.CancelledError:
            pass
        finally:
            logger.info("📈 [AUTO_SCANNER] 스캔 루프 종료")

    def _load_settings(self) -> Optional[AutoTradeSettings]:
        return get_auto_trade_settings_sync()

    async def _scan_once(self, settings: AutoTradeSettings) -> tuple:
        from utils.api_traffic_guard import mark_scan_end, mark_scan_start
        mark_scan_start()
        self._begin_scan_progress(settings)
        try:
            return await self._scan_once_inner(settings)
        finally:
            self._end_scan_progress()
            mark_scan_end()

    async def _scan_once_inner(self, settings: AutoTradeSettings) -> tuple:
        if not has_buy_conditions(settings):
            msg = "매수 조건 미설정 — 스캔 건너뜀"
            logger.info(f"📈 [AUTO_SCANNER] {msg}")
            log_activity("SCANNER", msg, "warn")
            return 0, 0

        open_avg = 0
        try:
            open_avg = await self._scan_jongga_open_avg_down(settings)
        except Exception as e:
            logger.exception(f"📈 [AUTO_SCANNER] 종가배팅 시초 물타기 오류: {e}")

        from utils.jongga_engine import in_open_avg_down_window
        from utils.market_hours import any_strategy_buy_window_open

        if in_open_avg_down_window() and not any_strategy_buy_window_open(settings):
            if open_avg:
                self.last_scan_by_strategy = {
                    "jongga": {
                        "label": _STRATEGY_SUMMARY_LABELS["jongga"],
                        "targets": 1,
                        "created": int(open_avg),
                        "stats": {},
                    }
                }
            return open_avg, 0

        halt = check_daily_limits(settings)
        if halt:
            logger.warning(f"📈 [AUTO_SCANNER] {halt} — 스캔 중지")
            log_activity("SCANNER", halt, "error")
            disable_auto_trade(halt)
            # 스캐너 태스크 자기취소는 하지 않음(is_enabled로 idle).
            # 매수 실행기만 멈추고 손절/동기화 루프는 반드시 유지.
            try:
                from core.app_context import _schedule_stop_loss_monitoring
                from managers.buy_order_executor import buy_order_executor

                _schedule_stop_loss_monitoring()
                if buy_order_executor.is_running:
                    await buy_order_executor.stop_processing()
                log_activity(
                    "SYSTEM",
                    f"{halt} — 신규매수 중단 · 손절/동기화 루프 유지",
                    "warn",
                )
            except Exception as e:
                logger.warning(f"📈 [AUTO_SCANNER] 일일 한도 중단 후처리 경고: {e}")
            return 0, 0

        block = new_buy_block_reason(settings)
        if block:
            logger.info(f"📈 [AUTO_SCANNER] {block} — 스캔 건너뜀")
            log_activity("SCANNER", f"{block} — 스캔 건너뜀", "warn")
            return 0, 0

        if await self._daily_buy_limit_reached(settings):
            msg = "1일 최대 매수 횟수 도달 — 스캔 건너뜀"
            logger.info(f"📈 [AUTO_SCANNER] {msg}")
            log_activity("SCANNER", msg, "warn")
            return 0, 0

        if await self._max_positions_reached(settings):
            from utils.auto_trade_engine import describe_open_position_slots, max_concurrent_positions_limit
            detail = {"holdings": 0, "reserved": 0, "total": 0}
            limit = max_concurrent_positions_limit(settings)
            for db in get_db():
                detail = describe_open_position_slots(db)
                break
            msg = (
                f"최대 동시 보유 종목 도달 — 일반 스캔 건너뜀 "
                f"({detail['total']}/{limit}: 보유 {detail['holdings']} + 대기 {detail['reserved']})"
            )
            logger.info(f"📈 [AUTO_SCANNER] {msg}")
            log_activity("SCANNER", msg, "warn")
            created = 0
            add_created = 0
            created_by: Dict[str, int] = defaultdict(int)
            # 종가배팅은 전역 슬롯과 별도 — 후보 수집 전에 먼저 시도
            try:
                jongga_n = await self._scan_jongga_session(settings)
                if jongga_n:
                    created += jongga_n
                    created_by["jongga"] += jongga_n
                jongga_legs = await self._scan_jongga_pig_legs(settings)
                if jongga_legs:
                    created += jongga_legs
                    created_by["jongga"] += jongga_legs
                    add_created += jongga_legs
            except Exception as e:
                logger.exception(f"📈 [AUTO_SCANNER] 종가배팅 처리 오류: {e}")
            if open_avg:
                created += open_avg
                created_by["jongga"] += open_avg
                add_created += open_avg
            self.last_scan_by_strategy = {
                key: {
                    "label": _STRATEGY_SUMMARY_LABELS[key],
                    "targets": 0,
                    "created": int(created_by.get(key) or 0),
                    "stats": {},
                }
                for key in _STRATEGY_SUMMARY_ORDER
                if int(created_by.get(key) or 0)
            }
            return created, 0

        created = 0
        add_created = 0
        stats: Dict[str, int] = defaultdict(int)
        stats_by: Dict[str, Dict[str, int]] = defaultdict(lambda: defaultdict(int))
        created_by: Dict[str, int] = defaultdict(int)
        scanned = 0
        self._market_risk_eval_cache = {}

        # 종가배팅: 시간창이 짧아 후보 수집·일반 루프보다 먼저
        try:
            self._update_scan_progress(phase="jongga")
            jongga_n = await self._scan_jongga_session(settings)
            if jongga_n:
                created += jongga_n
                created_by["jongga"] += jongga_n
            jongga_legs = await self._scan_jongga_pig_legs(settings)
            if jongga_legs:
                created += jongga_legs
                created_by["jongga"] += jongga_legs
                add_created += jongga_legs
        except Exception as e:
            logger.exception(f"📈 [AUTO_SCANNER] 종가배팅 처리 오류: {e}")
        try:
            ma_legs = await self._scan_ma1592_scale_legs(settings)
            if ma_legs:
                created += ma_legs
                created_by["ma1592"] += ma_legs
                add_created += ma_legs
        except Exception as e:
            logger.exception(f"📈 [AUTO_SCANNER] MA1592 분할 추가매수 오류: {e}")
        if open_avg:
            created += open_avg
            created_by["jongga"] += open_avg
            add_created += open_avg

        self._update_scan_progress(phase="collect", created=created)
        targets = await self._collect_targets(settings)
        if not targets:
            logger.debug("📈 [AUTO_SCANNER] 스캔 대상 없음")
            log_activity("SCANNER", "스캔 대상 0개 (관심종목·스크리너 조건 확인)", "info")
        if targets and os.getenv("SCANNER_DISPARITY_LOG", "").lower() in ("1", "true", "yes"):
            await self._log_disparity_observations(targets)

        targets_by = _count_targets_by_strategy(targets or [])
        gate_pause = _scan_throttle_from_limiter(settings)
        self._update_scan_progress(
            phase="evaluate",
            targets_total=len(targets or []),
            scanned=0,
            created=0,
            targets_by=dict(targets_by),
            gate_pause_sec=gate_pause,
        )
        pool_brief = _format_pool_brief(targets_by)
        start_msg = f"스캔 시작 — 대상 {len(targets or [])}개"
        if pool_brief:
            start_msg = f"{start_msg} ({pool_brief})"
        log_activity(
            "SCANNER",
            start_msg,
            "info",
            targets=len(targets or []),
            targets_by=dict(targets_by),
        )
        try:
            for item in targets or []:
                if await self._daily_buy_limit_reached(settings):
                    left = len(targets or []) - scanned
                    stats["skipped"] += left
                    # 남은 종목을 전략별로 미검사 처리
                    for rest in (targets or [])[scanned:]:
                        stats_by[_target_strategy_key(rest)]["skipped"] += 1
                    break
                if await self._max_positions_reached(settings):
                    left = len(targets or []) - scanned
                    stats["skipped"] += left
                    for rest in (targets or [])[scanned:]:
                        stats_by[_target_strategy_key(rest)]["skipped"] += 1
                    break
                sk = _target_strategy_key(item)
                self._update_scan_progress(
                    phase="evaluate",
                    current_code=item.get("stock_code"),
                    current_name=item.get("stock_name"),
                    scanned=scanned,
                    created=created,
                )
                ok, reason = await self._evaluate_and_signal(settings, item)
                stats[reason] += 1
                stats_by[sk][reason] += 1
                scanned += 1
                if ok:
                    created += 1
                    created_by[sk] += 1
                self._update_scan_progress(
                    scanned=scanned,
                    created=created,
                    current_code=item.get("stock_code"),
                    current_name=item.get("stock_name"),
                )
                if reason in _THROTTLE_REASONS:
                    pause = _scan_throttle_from_limiter(settings)
                    self._update_scan_progress(gate_pause_sec=pause)
                    await asyncio.sleep(pause)
                else:
                    await asyncio.sleep(0)

            self._update_scan_progress(phase="pyramiding", current_code=None, current_name=None)
            add_created_pyr = await self._scan_pyramiding_adds(settings)
            if add_created_pyr:
                created += add_created_pyr
                add_created += add_created_pyr
                created_by["legacy"] += add_created_pyr
            try:
                ma_legs = await self._scan_ma1592_scale_legs(settings)
                if ma_legs:
                    created += ma_legs
                    add_created += ma_legs
                    created_by["ma1592"] += ma_legs
            except Exception as e:
                logger.exception(f"📈 [AUTO_SCANNER] MA1592 분할 추가매수 오류: {e}")
        finally:
            summary_lines = _format_scan_summary(
                stats,
                len(targets),
                created,
                settings,
                add_created=add_created,
                targets_by=targets_by,
                stats_by={k: dict(v) for k, v in stats_by.items()},
                created_by=dict(created_by),
            )
            self.last_scan_by_strategy = {
                key: {
                    "label": _STRATEGY_SUMMARY_LABELS[key],
                    "targets": int(targets_by.get(key) or 0),
                    "created": int(created_by.get(key) or 0),
                    "stats": dict(stats_by.get(key) or {}),
                }
                for key in _STRATEGY_SUMMARY_ORDER
                if int(targets_by.get(key) or 0) or int(created_by.get(key) or 0)
            }
            for line in summary_lines:
                logger.info(f"📈 [AUTO_SCANNER] {line}")
                log_activity(
                    "SCANNER",
                    line,
                    "info",
                    targets=len(targets),
                    signals=created,
                    scan_stats=dict(stats),
                    targets_by=dict(targets_by),
                    created_by=dict(created_by),
                )
            _log_ma1592_scan_heartbeat(
                settings,
                dict(targets_by),
                {k: dict(v) for k, v in stats_by.items()},
                dict(created_by),
            )
        return created, len(targets)


auto_trade_scanner = AutoTradeScanner()
