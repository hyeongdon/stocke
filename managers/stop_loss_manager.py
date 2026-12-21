import logging
import asyncio
import time
from datetime import datetime, date
from typing import Any, Dict, List, Optional, Set, Tuple
from sqlalchemy.orm import Session

from api.kiwoom_api import KiwoomAPI
from core.models import (
    Position,
    SellOrder,
    AutoTradeSettings,
    get_auto_trade_settings_row,
    get_db,
)
from core.config import Config, get_account_mode
from utils.debug_tracer import debug_tracer
from utils.auto_trade_activity_log import log_activity
from utils.market_hours import (
    in_linked_trading_session,
    is_krx_session,
    is_stop_loss_monitoring_session,
    linked_trading_session_window_str,
    seconds_until_stop_loss_monitoring,
    stop_loss_monitoring_window_str,
)
from utils.auto_trade_engine import get_auto_trade_settings_sync
from utils.datetime_kst import as_kst, now_kst, utc_now_naive
from utils import engine_heartbeat
from notifications.trade_alert import notify_sell_filled_async, sell_fill_snapshot

from managers.stop_loss_helpers import (  # noqa: F401 — 하위 호환 re-export
    NO_STOP_EXIT_KEYS,
    NO_STOP_STRATEGIES,
    SELL_REASON_PRIORITY,
    STALE_SELL_ORDER_MINUTES,
    _buy_age_seconds,
    _collapse_duplicate_holdings,
    _holding_rows_for_code,
    _required_missing_confirms,
    _sell_price_tag,
    _sell_reason_display,
    _sell_reason_rank,
    _strategy_key_name,
    _within_buy_settle_grace,
    classify_breakout_structure,
    completed_sell_quantity,
    effective_sellable_qty,
    is_sell_qty_shortage_error,
    is_unfilled_sell_side,
    remaining_position_quantity,
)
from managers.stop_loss_exit_levels import ExitLevelsMixin
from managers.stop_loss_reconcile import ReconcileMixin
from managers.stop_loss_orders import SellOrderMixin
from managers.stop_loss_strategy_exits import StrategyExitsMixin

logger = logging.getLogger(__name__)


class StopLossManager(ExitLevelsMixin, ReconcileMixin, SellOrderMixin, StrategyExitsMixin):
    """손절/익절 모니터링 매니저"""
    
    def __init__(self):
        self.kiwoom_api = KiwoomAPI()
        self.is_running = False
        self.monitoring_interval = 30  # 30초마다 모니터링 (잔고·차트 캐시로 API 부하 완화)
        self.auto_trade_settings = None
        # 일봉 ATR — 종목당 하루 1회 계산 (장중 변동성만 반영)
        self._atr_daily_cache: Dict[str, Tuple[float, date]] = {}
        # code -> (peak, buy_iso, monotonic_ts) — TTL 없으면 장중 고점 갱신이 멈춤
        self._since_buy_peak_cache: Dict[str, Tuple[int, str, float]] = {}
        self._since_buy_peak_cache_ttl_sec = 20.0
        self._last_cycle_at: Optional[datetime] = None
        self._last_heartbeat_msg: Optional[str] = None
        # 마지막 잔고(kt00004) 조회 성공 시각·보유 종목 — Ops 잔고 정합 판정용
        self._last_balance_ok_at: Optional[datetime] = None
        self._last_account_codes: Set[str] = set()
        self._loop_active = False
        self._monitor_task: Optional[asyncio.Task] = None
        self._off_hours_logged = False
        # 상따(전략별) 소프트 카운터 — 메모리 캐시 (프로세스 재시작 시 초기화됨)
        self._sangtta_soft_counters: Dict[int, int] = {}
        self._breakout_soft_counters: Dict[int, int] = {}
        self._legacy_ema_state: Dict[int, Dict[str, Any]] = {}
        # 앱 매도 없는 '계좌 미보유' 청산 — 연속 미확인 횟수 (position_id → count)
        self._account_missing_strikes: Dict[int, int] = {}
        # 800033 직후에는 키움 미체결 잔량이 해제될 시간을 확보한다.
        self._sell_qty_shortage_cooldown: Dict[int, float] = {}
        self._sell_qty_shortage_cooldown_sec = 90.0
        # 대시보드·모니터 동시 동기화로 잔고 API가 중첩되지 않게
        self._holdings_sync_lock = asyncio.Lock()

    def _settings_for_session(self) -> Optional[AutoTradeSettings]:
        return get_auto_trade_settings_sync()

    def invalidate_settings_cache(self) -> None:
        """설정 저장 후 인메모리 캐시 제거."""
        self.auto_trade_settings = None

    def is_monitoring_active(self) -> bool:
        """손절 모니터 세션 여부 — 거래일 08:00~19:30 (매수 창과 무관)."""
        return is_stop_loss_monitoring_session(self._settings_for_session())

    def monitoring_task_running(self) -> bool:
        return self._loop_active or (
            self._monitor_task is not None and not self._monitor_task.done()
        )

    def account_sync_snapshot(self) -> Dict[str, Any]:
        """마지막 잔고 조회 결과 — Ops 헬스가 API 호출 없이 정합성을 판정하는 데 사용."""
        return {
            "last_balance_ok_at": self._last_balance_ok_at,
            "account_codes": set(self._last_account_codes),
            "missing_strikes": dict(self._account_missing_strikes),
        }

    def schedule_monitoring(self) -> bool:
        """모니터링 루프 1개만 예약 (동기 — create_task 전에 호출)."""
        if self.monitoring_task_running():
            return False
        self.is_running = True
        return True

    def attach_monitor_task(self, task: asyncio.Task) -> None:
        self._monitor_task = task

    async def start_monitoring(self):
        """손절/익절 모니터링 시작"""
        if self._loop_active:
            logger.debug("🛡️ [STOP_LOSS] 모니터링 루프 이미 실행 중 — 중복 시작 무시")
            return
        self._loop_active = True
        if not self.is_running:
            self.is_running = True

        logger.info("🛡️ [STOP_LOSS] 손절/익절 모니터링 시작")
        log_activity("SELL", f"손절/익절 모니터 시작 ({self.monitoring_interval}초 주기)", "info")
        
        try:
            while self.is_running:
                engine_heartbeat.beat(engine_heartbeat.STOP_LOSS)
                await self._load_auto_trade_settings()

                if not self.is_monitoring_active():
                    if not self._off_hours_logged:
                        settings = self._settings_for_session()
                        nxt = seconds_until_stop_loss_monitoring(settings)
                        window = stop_loss_monitoring_window_str()
                        mins = max(1, nxt // 60)
                        log_activity(
                            "SELL",
                            f"장외 — 손절/익절 모니터 일시 중지 ({window}, 약 {mins}분 후 재개)",
                            "info",
                        )
                        logger.info(
                            "🛡️ [STOP_LOSS] 장외 대기 — 다음 모니터까지 %ds (%s)",
                            nxt,
                            window,
                        )
                        self._off_hours_logged = True
                    engine_heartbeat.beat(engine_heartbeat.STOP_LOSS, "장외대기")
                    settings = self._settings_for_session()
                    await asyncio.sleep(seconds_until_stop_loss_monitoring(settings))
                    continue

                if self._off_hours_logged:
                    log_activity(
                        "SELL",
                        f"손절/익절 모니터 재개 ({self.monitoring_interval}초 주기)",
                        "info",
                    )
                    self._off_hours_logged = False

                # 매도 체결 확인 → 잔고·현재가 동기화 (대시보드 live와 동일 락)
                await self.sync_holdings_from_api(force=True)

                # 장마감 전량청산 — 자동매매 ON/OFF 무관 (설정만 켜져 있으면 실행)
                if self._is_in_liquidation_window():
                    await self._run_market_close_liquidation()
                    await self._log_cycle_heartbeat(mode="장마감청산")
                    await asyncio.sleep(30)
                    continue
                elif self.auto_trade_settings:
                    # 보유 청산 판단: 매수 OFF·전략 매수창과 무관, 08:00~19:30(NXT 포함)
                    await self._monitor_positions()
                    await self._log_cycle_heartbeat(mode="손절점검")
                else:
                    logger.debug("🛡️ [STOP_LOSS] 설정 없음 — 손절·익절 판단 건너뜀")
                    await self._log_cycle_heartbeat(mode="동기화")
                
                await asyncio.sleep(self.monitoring_interval)
        except Exception as e:
            logger.error(f"🛡️ [STOP_LOSS] 모니터링 중 오류: {e}")
        finally:
            self.is_running = False
            self._loop_active = False
            self._monitor_task = None
            logger.info("🛡️ [STOP_LOSS] 손절/익절 모니터링 종료")
    
    async def stop_monitoring(self):
        """손절/익절 모니터링 중지"""
        logger.info("🛡️ [STOP_LOSS] 손절/익절 모니터링 중지 요청")
        log_activity("SELL", "손절/익절 모니터 중지", "warn")
        self.is_running = False
    
    async def _load_auto_trade_settings(self):
        """자동매매 설정 로드"""
        try:
            for db in get_db():
                session: Session = db
                settings = get_auto_trade_settings_row(session)
                if settings:
                    self.auto_trade_settings = settings
                    logger.debug(f"🛡️ [STOP_LOSS] 자동매매 설정 로드: 활성화={settings.is_enabled}, 손절={settings.stop_loss_rate}%, 익절={settings.take_profit_rate}%")
                else:
                    logger.warning("🛡️ [STOP_LOSS] 자동매매 설정이 없습니다.")
                break
        except Exception as e:
            logger.error(f"🛡️ [STOP_LOSS] 자동매매 설정 로드 오류: {e}")

    @staticmethod
    def strategy_stop_loss_rate(
        settings: Optional["AutoTradeSettings"],
        strategy_key: Optional[str],
    ) -> Optional[float]:
        """전략에 실제 적용되는 고정 손절률을 반환한다."""
        if not settings:
            return None
        sk = _strategy_key_name(strategy_key)
        if sk in NO_STOP_STRATEGIES:
            return None
        field = {
            "breakout": "breakout_stop_loss_pct",
            "ymgp": "ymgp_stop_loss_pct",
            "jongga": "jongga_stop_loss_pct",
            "ma1592": "ma1592_stop_pct",
        }.get(sk, "stop_loss_rate")
        rate = StopLossManager._num(getattr(settings, field, None))
        if rate is None and field != "stop_loss_rate":
            rate = StopLossManager._num(getattr(settings, "stop_loss_rate", None))
        return rate

    @staticmethod
    def overlay_global_exit_settings(
        ex: Optional[dict],
        buy_price: int,
        settings: Optional["AutoTradeSettings"],
        strategy_key: Optional[str] = None,
    ) -> dict:
        """exit_levels에 전략별 설정 손절율·%손절가를 명시한다."""
        out = dict(ex or {})
        if _strategy_key_name(strategy_key) in NO_STOP_STRATEGIES:
            for k in NO_STOP_EXIT_KEYS:
                out[k] = None
            out["trailing_active"] = False
            out["trailing_armed"] = False
            out["levels"] = []
            out["stop_policy"] = NO_STOP_STRATEGIES[_strategy_key_name(strategy_key)]
            return out
        if not settings or not buy_price:
            return out
        sl = StopLossManager.strategy_stop_loss_rate(settings, strategy_key)
        if sl:
            pct_px = int(buy_price * (1 - abs(sl) / 100.0))
            out["stop_loss_rate"] = sl
            out["stop_loss_price_pct"] = pct_px
            levels = [
                lv for lv in (out.get("levels") or [])
                if not (lv.get("reason") == "STOP_LOSS" and lv.get("method") == "PCT")
            ]
            levels.append({"reason": "STOP_LOSS", "price": pct_px, "method": "PCT"})
            out["levels"] = levels
            if levels:
                best = max(levels, key=lambda lv: int(lv["price"]))
                out["effective_stop_price"] = int(best["price"])
                out["effective_stop_reason"] = best["reason"]
                cur = int(out.get("current_price") or 0)
                if cur > 0:
                    out["stop_distance_pct"] = round(
                        (cur - int(best["price"])) / cur * 100, 2,
                    )
        tp = StopLossManager._num(settings.take_profit_rate)
        if tp is not None:
            out["take_profit_rate_setting"] = tp
        return out

    @staticmethod
    def propagate_exit_settings_to_holdings(session: Session) -> int:
        """설정 저장 시 보유 포지션의 손절/익절 % 스냅샷을 전역 설정과 동기화."""
        from core.models import Position

        settings = get_auto_trade_settings_row(session)
        if not settings:
            return 0
        updated = 0
        for pos in session.query(Position).filter(Position.status == "HOLDING").all():
            if str(getattr(pos, "strategy_key", None) or "").strip().lower() == "fractal":
                continue
            sl = StopLossManager.strategy_stop_loss_rate(settings, pos.strategy_key)
            if sl is not None:
                pos.stop_loss_rate = sl
            pos.take_profit_rate = settings.take_profit_rate
            updated += 1
        return updated

    async def _log_cycle_heartbeat(self, mode: str = "동기화"):
        """모니터링 주기마다 — 보유·손익 요약을 활동 로그에 남김 (대시보드 가시성)."""
        engine_heartbeat.beat(engine_heartbeat.STOP_LOSS, mode)
        try:
            rows: List[Position] = []
            for db in get_db():
                rows = db.query(Position).filter(Position.status == "HOLDING").all()
                break

            pl_sum = sum(int(p.current_profit_loss or 0) for p in rows)
            auto_on = bool(self.auto_trade_settings and self.auto_trade_settings.is_enabled)
            session_txt = (
                "손절세션" if is_stop_loss_monitoring_session() else "모니터외"
            )
            snippets = [
                f"{p.stock_name} {float(p.current_profit_loss_rate or 0):+.1f}%"
                for p in rows[:4]
            ]
            if len(rows) > 4:
                snippets.append(f"+{len(rows) - 4}종")
            detail = ", ".join(snippets) if snippets else "보유 없음"

            msg = (
                f"{mode} · {session_txt} · 자동매매 {'ON' if auto_on else 'OFF'} · "
                f"HOLDING {len(rows)} · 합산 {pl_sum:+,}원 · {detail}"
            )
            now = now_kst()
            if (
                self._last_heartbeat_msg == msg
                and self._last_cycle_at
                and (now - self._last_cycle_at).total_seconds() < 30
            ):
                return
            log_activity("SYNC", msg, "info")
            self._last_heartbeat_msg = msg
            self._last_cycle_at = now
        except Exception as e:
            logger.debug(f"🛡️ [STOP_LOSS] heartbeat 로그 생략: {e}")
    
    @debug_tracer.trace_async(component="STOP_LOSS")
    async def _monitor_positions(self):
        """포지션 모니터링"""
        try:
            debug_tracer.log_checkpoint("포지션 조회 시작", "STOP_LOSS")
            
            # HOLDING 상태인 포지션들 조회
            positions = await self._get_active_positions()
            
            debug_tracer.log_checkpoint(f"조회된 포지션 개수: {len(positions)}", "STOP_LOSS")
            
            if not positions:
                logger.debug("🛡️ [STOP_LOSS] 모니터링할 포지션이 없습니다.")
                return
            
            ladder_n = sum(
                1 for p in positions
                if str(getattr(p, "strategy_key", "") or "").strip().lower() == "rsi_ladder"
            )
            check_n = len(positions) - ladder_n
            logger.info(
                f"🛡️ [STOP_LOSS] 손절점검 {check_n}개"
                + (f" · 사다리 {ladder_n}개 제외(pending_sell만)" if ladder_n else "")
            )
            holdings_map, _ = await self._fetch_balance_holdings()

            for idx, position in enumerate(positions, 1):
                engine_heartbeat.beat(engine_heartbeat.STOP_LOSS, "손절점검")
                try:
                    code = KiwoomAPI.normalize_stock_code(position.stock_code)
                    holding = holdings_map.get(code)
                    sk = str(getattr(position, "strategy_key", "") or "").strip().lower()
                    # 사다리: 최대 10차 물타기 — 손절%·트레일·고점 API 점검 제외.
                    # 15:05 판정 pending_sell 실행만 남긴다.
                    if sk == "rsi_ladder":
                        debug_tracer.log_checkpoint(
                            f"[{idx}/{len(positions)}] 사다리 제외(매도대기만): "
                            f"{position.stock_name}({position.stock_code})",
                            "STOP_LOSS",
                        )
                        if holding:
                            from utils.eval_pnl import apply_holding_to_position
                            apply_holding_to_position(position, holding)
                        px = int(position.current_price or position.buy_price or 0)
                        peak = int(
                            getattr(position, "peak_price", None)
                            or position.buy_price
                            or px
                            or 0
                        )
                        if px > 0:
                            await self._monitor_ladder_exit(position, px, peak)
                        continue
                    debug_tracer.log_checkpoint(
                        f"[{idx}/{len(positions)}] 포지션 점검: "
                        f"{position.stock_name}({position.stock_code})",
                        "STOP_LOSS",
                    )
                    await self._check_position_stop_loss(position, holding)
                except Exception as e:
                    logger.error(f"🛡️ [STOP_LOSS] 포지션 모니터링 오류 (ID: {position.id}): {e}")
                
                if idx < len(positions):
                    from api.api_rate_limiter import api_rate_limiter
                    gap = float(getattr(api_rate_limiter, "min_call_interval", 0.25) or 0.25)
                    await asyncio.sleep(max(0.2, min(gap, 1.0)))
                
        except Exception as e:
            logger.error(f"🛡️ [STOP_LOSS] 포지션 모니터링 중 오류: {e}")
    
    async def _get_active_positions(self) -> List[Position]:
        """활성 포지션 조회 (실제 보유 종목과 대조)"""
        positions = []
        for db in get_db():
            try:
                session: Session = db
                db_positions = session.query(Position).filter(
                    Position.status == "HOLDING"
                ).all()
                
                # 실제 계좌 보유 종목 조회 (선택적 - 실패해도 계속 진행)
                account_number = Config.KIWOOM_MOCK_ACCOUNT_NUMBER if Config.KIWOOM_USE_MOCK_ACCOUNT else Config.KIWOOM_ACCOUNT_NUMBER
                account_balance = None
                actual_holdings = set()
                
                try:
                    account_balance = await self.kiwoom_api.get_account_balance(account_number)
                    
                    # 실제 보유 종목 코드 목록
                    if account_balance and 'stk_acnt_evlt_prst' in account_balance:
                        for holding in account_balance['stk_acnt_evlt_prst']:
                            actual_holdings.add(
                                KiwoomAPI.normalize_stock_code(holding.get('stk_cd', ''))
                            )
                        logger.debug(f"🛡️ [STOP_LOSS] 실제 보유 종목: {len(actual_holdings)}개 - {actual_holdings}")
                    else:
                        logger.debug(f"🛡️ [STOP_LOSS] 계좌 조회 결과 없음 (API 제한 또는 보유 종목 없음)")
                except Exception as e:
                    logger.debug(f"🛡️ [STOP_LOSS] 계좌 조회 실패 (계속 진행): {e}")
                
                # 계좌 조회 성공 시에만 검증, 실패 시에는 DB의 모든 HOLDING Position 사용
                if actual_holdings:
                    # DB 포지션 중 실제로 보유한 종목만 필터링
                    verified_positions = []
                    excluded_count = 0
                    for pos in db_positions:
                        if KiwoomAPI.normalize_stock_code(pos.stock_code) in actual_holdings:
                            verified_positions.append(pos)
                            logger.debug(f"🛡️ [STOP_LOSS] 포지션 검증 완료: {pos.stock_name}({pos.stock_code})")
                        else:
                            excluded_count += 1
                    
                    if excluded_count > 0:
                        logger.debug(f"🛡️ [STOP_LOSS] 실제 보유하지 않은 포지션 {excluded_count}개 제외됨")
                    
                    positions = verified_positions
                else:
                    # 계좌 조회 실패 시 DB의 모든 HOLDING Position 사용 (현재가 업데이트는 계속 수행)
                    # API 제한으로 인한 실패는 정상적인 상황이므로 WARNING 대신 DEBUG로 로그
                    positions = db_positions
                    logger.debug(f"🛡️ [STOP_LOSS] 계좌 조회 실패 (API 제한 가능) - DB의 모든 HOLDING Position 사용 ({len(positions)}개)")
                break
            except Exception as e:
                logger.error(f"🛡️ [STOP_LOSS] 포지션 조회 오류: {e}")
                import traceback
                logger.error(f"🛡️ [STOP_LOSS] 스택 트레이스: {traceback.format_exc()}")
                continue
        
        return positions

    async def _update_position_tracking(self, position_id: int, peak_price: int, stop_line_price: Optional[int]):
        """고점/유효 손절선 저장"""
        try:
            for db in get_db():
                session: Session = db
                p = session.query(Position).filter(Position.id == position_id).first()
                if p:
                    p.peak_price = int(peak_price)
                    if stop_line_price is not None:
                        p.stop_loss_price = int(stop_line_price)
                    session.commit()
                break
        except Exception as e:
            logger.error(f"🛡️ [STOP_LOSS] 포지션 추적 업데이트 오류: {e}")

    @debug_tracer.trace_async(component="STOP_LOSS")
    async def _check_position_stop_loss(self, position: Position, holding: Optional[dict] = None):
        """개별 포지션 청산 판단.
        패턴 B: 시작% 도달 → trailing_armed + floor 잠금(이후 고점 보정으로 해제하지 않음),
        고점 따라 트레일링(바닥 이하로 선 하락 없음).
        """
        try:
            # 사다리는 _monitor_positions 에서 손절점검 루프를 건너뛴다.
            # 다른 경로로 호출돼도 고점 API·손절% 점검은 하지 않는다.
            if str(getattr(position, "strategy_key", "") or "").strip().lower() == "rsi_ladder":
                if holding:
                    from utils.eval_pnl import apply_holding_to_position
                    apply_holding_to_position(position, holding)
                px = int(position.current_price or position.buy_price or 0)
                peak = int(
                    getattr(position, "peak_price", None) or position.buy_price or px or 0
                )
                if px > 0:
                    await self._monitor_ladder_exit(position, px, peak)
                return

            if holding:
                from utils.eval_pnl import apply_holding_to_position
                apply_holding_to_position(position, holding)
                current_price = position.current_price
            else:
                current_price = None

            # NXT 등 KRX 외: 잔고 cur_pr(종가)보다 통합시세 우선 — 손절 판단·표시 일치
            if (not current_price) or (
                is_stop_loss_monitoring_session() and not is_krx_session()
            ):
                live_px = await self._get_current_price(position.stock_code)
                if live_px:
                    current_price = live_px
                    position.current_price = live_px

            if not current_price:
                logger.warning(f"🛡️ [STOP_LOSS] 현재가 조회 실패 - {position.stock_name}")
                return

            s = self.auto_trade_settings
            buy_price = position.buy_price or current_price

            # 손익 — live 시세면 잔고 lspft(종가) 대신 매입×현재가
            holding_for_pl = (
                None
                if (
                    is_stop_loss_monitoring_session()
                    and not is_krx_session()
                )
                else holding
            )
            profit_loss, profit_loss_rate = self._calc_profit(
                position, current_price, holding_for_pl,
            )
            if holding:
                await self._sync_position_from_api(position.id, holding)
            await self._update_position_price(
                position.id, current_price, profit_loss, profit_loss_rate,
            )

            # 고점 갱신 (매수 시각 이후 고가만)
            peak = await self._resolve_position_peak(position, int(current_price), allow_api=True)

            is_breakout = getattr(position, "strategy_key", None) == "breakout"
            is_ymgp = getattr(position, "strategy_key", None) == "ymgp"
            is_jongga = getattr(position, "strategy_key", None) == "jongga"
            is_fractal = getattr(position, "strategy_key", None) == "fractal"

            if is_fractal:
                stop_px = int(getattr(position, "stop_loss_price", None) or 0)
                tp_px = int(getattr(position, "take_profit_price", None) or 0)
                sell_reason = None
                detail = ""
                if stop_px > 0 and int(current_price) <= stop_px:
                    sell_reason = "STOP_LOSS"
                    detail = (
                        f"프랙탈 손절: 현재 {int(current_price):,} ≤ {stop_px:,} "
                        f"(진입시 50EMA 스냅샷)"
                    )
                elif tp_px > 0 and int(current_price) >= tp_px:
                    sell_reason = "TAKE_PROFIT"
                    detail = (
                        f"프랙탈 익절: 현재 {int(current_price):,} ≥ {tp_px:,} (R:R)"
                    )
                else:
                    liq_on = bool(getattr(s, "fractal_liquidate_before_close", True))
                    if liq_on:
                        t = getattr(s, "fractal_liquidate_time", None) or "15:10"
                        try:
                            lh, lm = map(int, str(t).split(":"))
                            kst = as_kst()
                            if (kst.hour, kst.minute) >= (lh, lm) and kst.hour < 16:
                                sell_reason = "MARKET_CLOSE"
                                detail = f"프랙탈 당일청산 ({t})"
                        except Exception:
                            pass
                await self._update_position_tracking(position.id, peak, stop_px or None)
                if sell_reason:
                    from utils.sell_reason_labels import classify_exit_reason
                    classified = classify_exit_reason(
                        sell_reason,
                        profit_loss=profit_loss,
                        profit_loss_rate=profit_loss_rate,
                    )
                    if classified != sell_reason:
                        detail = (
                            f"{sell_reason}→{classified} | {detail}"
                            if detail
                            else f"{sell_reason}→{classified}"
                        )
                        sell_reason = classified
                    if await self._has_any_pending_sell_order(position.id):
                        await self._prepare_sell(position.id, sell_reason)
                    if await self._has_pending_sell_order(position.id, for_reason=sell_reason):
                        return
                    await self._execute_sell_order(
                        position, current_price, sell_reason, detail,
                    )
                return

            is_ma1592 = getattr(position, "strategy_key", None) == "ma1592"
            if is_ma1592:
                await self._monitor_ma1592_exit(
                    position, current_price, peak, buy_price,
                    profit_loss, profit_loss_rate, s,
                )
                return

            if getattr(position, "strategy_key", None) == "rwm_bowl":
                await self._monitor_rwm_exit(
                    position, int(current_price), peak, profit_loss, profit_loss_rate,
                )
                return

            # 종가배팅: 매수 당일은 청산 모니터 스킵, 익일부터 고정손절·트레일
            if is_jongga:
                from utils.jongga_engine import is_exit_management_day
                if not is_exit_management_day(getattr(position, "buy_time", None)):
                    await self._update_position_tracking(position.id, peak, None)
                    return

            if is_breakout:
                trail_start = self._num(getattr(s, "breakout_trailing_start_pct", None))
            elif is_ymgp:
                trail_start = self._num(getattr(s, "ymgp_trailing_start_pct", None))
            elif is_jongga:
                trail_start = self._num(getattr(s, "jongga_trailing_start_pct", None))
            else:
                trail_start = self._num(s.take_profit_rate)
            trail_start_val = trail_start if trail_start and trail_start > 0 else None
            stored_peak = int(getattr(position, "peak_price", None) or buy_price)
            if peak != stored_peak:
                await self._update_position_tracking(position.id, peak, None)
                position.peak_price = peak

            trailing_armed, trailing_floor = await self._guard_trailing_arm_state(
                position, buy_price, peak, trail_start_val,
            )
            if trailing_armed and trailing_floor:
                old_floor = int(getattr(position, "trailing_floor_price", None) or 0)
                need_arm = not getattr(position, "trailing_armed", False)
                need_raise = int(trailing_floor) > old_floor
                if need_arm or need_raise:
                    await self._persist_trailing_floor(
                        position.id, int(trailing_floor), arm=need_arm,
                    )
                    position.trailing_armed = True
                    position.trailing_floor_price = int(trailing_floor)

            sell_reason = None
            detail = ""
            ymgp_sell_qty = None

            # Phase3: 상따 전용 soft/hard 임계 (상한가 이탈, 급락룰)
            try:
                if getattr(position, "strategy_key", None) == "sangtta":
                    lim_soft = float(getattr(s, "limit_break_soft_pct", 2.0) or 2.0)
                    lim_hard = float(getattr(s, "limit_break_hard_pct", 3.0) or 3.0)
                    drop_soft = float(getattr(s, "sharp_drop_soft_pct", 3.0) or 3.0)
                    drop_hard = float(getattr(s, "sharp_drop_hard_pct", 5.0) or 5.0)
                    soft_required = int(getattr(s, "soft_confirm_polls", 3) or 3)

                    # 상한가(approx): 전일 종가 기준 30% 상한가 근사치
                    ul_price = None
                    try:
                        code = KiwoomAPI.normalize_stock_code(position.stock_code or "")
                        daily = await self.kiwoom_api.get_stock_chart_data(code, "1D")
                        if daily and len(daily) >= 2:
                            prev = daily[-2]
                            prev_close = int(prev.get("close") or 0)
                            if prev_close > 0:
                                ul_price = int(prev_close * 1.3)
                    except Exception:
                        ul_price = None

                    # 상한가 터치 여부(매수 이후 고점이 상한가 근처였는지)
                    touched_upper = False
                    try:
                        if ul_price and peak and peak >= int(ul_price * 0.999):
                            touched_upper = True
                    except Exception:
                        touched_upper = False

                    # 상한가 이탈 판단 (HARD 즉시, SOFT 연속 확인)
                    if ul_price and touched_upper:
                        soft_px = int(ul_price * (1 - lim_soft / 100.0))
                        hard_px = int(ul_price * (1 - lim_hard / 100.0))
                        if current_price <= hard_px:
                            sell_reason = "STOP_LOSS"
                            detail = f"상한가 이탈(HARD): 현재 {current_price:,} ≤ {hard_px:,} (상한가 {ul_price:,})"
                        elif current_price <= soft_px:
                            cnt = self._sangtta_soft_counters.get(position.id, 0) + 1
                            self._sangtta_soft_counters[position.id] = cnt
                            if cnt >= soft_required:
                                sell_reason = "STOP_LOSS"
                                detail = f"상한가 이탈(SOFT≧{soft_required}회): 현재 {current_price:,} ≤ {soft_px:,} (상한가 {ul_price:,})"
                            else:
                                log_activity("SELL", f"상따 SOFT 경고 {position.stock_name}: {cnt}/{soft_required} (현재 {current_price:,} ≤ {soft_px:,})", "warn", stock_code=position.stock_code)
                        else:
                            if self._sangtta_soft_counters.get(position.id):
                                self._sangtta_soft_counters[position.id] = 0

                    # 급락룰 — 당일고 대비 SOFT/HARD
                    if not sell_reason and peak and peak > 0:
                        soft_px2 = int(peak * (1 - drop_soft / 100.0))
                        hard_px2 = int(peak * (1 - drop_hard / 100.0))
                        if current_price <= hard_px2:
                            sell_reason = "STOP_LOSS"
                            detail = f"급락(HARD): 현재 {current_price:,} ≤ {hard_px2:,} (고점 {peak:,})"
                        elif current_price <= soft_px2:
                            cnt2 = self._sangtta_soft_counters.get(position.id, 0) + 1
                            self._sangtta_soft_counters[position.id] = cnt2
                            if cnt2 >= soft_required:
                                sell_reason = "STOP_LOSS"
                                detail = f"급락(SOFT≧{soft_required}회): 현재 {current_price:,} ≤ {soft_px2:,} (고점 {peak:,})"
                            else:
                                log_activity("SELL", f"상따 급락 SOFT 경고 {position.stock_name}: {cnt2}/{soft_required} (현재 {current_price:,} ≤ {soft_px2:,})", "warn", stock_code=position.stock_code)
                        else:
                            if self._sangtta_soft_counters.get(position.id):
                                self._sangtta_soft_counters[position.id] = 0
            except Exception as e:
                logger.debug(f"🛡️ [STOP_LOSS] 상따 전용 임계 적용 오류: {e}")

            # 수급 돌파 전용 구조 이탈 — 고정손절·트레일보다 먼저 평가
            try:
                if not sell_reason and getattr(position, "strategy_key", None) == "breakout":
                    level = int(getattr(position, "breakout_level_price", None) or 0)
                    soft_pct = float(getattr(s, "struct_break_soft_pct", 1.0) or 1.0)
                    hard_pct = float(getattr(s, "struct_break_hard_pct", 2.0) or 2.0)
                    soft_required = max(1, int(getattr(s, "soft_confirm_polls", 3) or 3))
                    state = classify_breakout_structure(
                        int(current_price), level, soft_pct, hard_pct,
                    )
                    if state == "HARD":
                        self._breakout_soft_counters[position.id] = 0
                        sell_reason = "STOP_LOSS"
                        detail = (
                            f"구조 이탈(HARD): 현재 {current_price:,} ≤ "
                            f"{int(level * (1 - hard_pct / 100)):,} (돌파레벨 {level:,})"
                        )
                    elif state == "SOFT":
                        count = self._breakout_soft_counters.get(position.id, 0) + 1
                        self._breakout_soft_counters[position.id] = count
                        if count >= soft_required:
                            sell_reason = "STOP_LOSS"
                            detail = (
                                f"구조 이탈(SOFT≧{soft_required}회): 현재 {current_price:,} ≤ "
                                f"{int(level * (1 - soft_pct / 100)):,} (돌파레벨 {level:,})"
                            )
                        else:
                            log_activity(
                                "SELL",
                                f"돌파 구조 SOFT 경고 {position.stock_name}: "
                                f"{count}/{soft_required} (레벨 {level:,})",
                                "warn",
                                stock_code=position.stock_code,
                            )
                    else:
                        self._breakout_soft_counters[position.id] = 0
                    if level <= 0:
                        logger.warning(
                            f"🛡️ [STOP_LOSS] 돌파 레벨 없음 — 고정손절로 폴백: "
                            f"{position.stock_name} #{position.id}"
                        )
            except Exception as e:
                logger.debug(f"🛡️ [STOP_LOSS] 돌파 구조 이탈 적용 오류: {e}")

            # 역매공파: 기준봉/MA 손절 · 분할 익절 (전량·부분)
            try:
                if not sell_reason and getattr(position, "strategy_key", None) == "ymgp":
                    from utils.ymgp_engine import (
                        compute_mas,
                        mark_stopped,
                        partial_sell_qty,
                        stop_invalidated,
                        take_profit_target,
                    )
                    ref = {
                        "high": getattr(position, "ymgp_ref_high", None),
                        "low": getattr(position, "ymgp_ref_low", None)
                            or getattr(position, "breakout_level_price", None),
                        "open": getattr(position, "ymgp_ref_open", None),
                    }
                    bars = await self._ymgp_daily_bars(position.stock_code)
                    mas = compute_mas(bars or [], s) if bars else {}
                    inv, inv_detail = stop_invalidated(
                        int(current_price), ref, mas, s, use_close_vs_ma=True,
                    )
                    if inv:
                        sell_reason = "STOP_LOSS"
                        detail = f"역매공파 무효화: {inv_detail}"
                        mark_stopped(position.stock_code, s)
                    elif getattr(s, "ymgp_enable_partial_tp", True):
                        tp_stage = int(getattr(position, "ymgp_tp_stage", None) or 0)
                        box = None
                        if bars:
                            from utils.ymgp_engine import _box_stats, _as_int
                            box = _box_stats(bars, _as_int(s, "ymgp_box_days", 15))
                        target, tlabel = take_profit_target(tp_stage, box, mas)
                        if target and current_price >= float(target):
                            qty = int(position.buy_quantity or 0)
                            sell_n = partial_sell_qty(qty, tp_stage, s)
                            if sell_n >= qty:
                                sell_reason = "TAKE_PROFIT"
                                detail = f"역매공파 {tlabel} 전량 ({current_price:,} ≥ {float(target):,.0f})"
                                ymgp_sell_qty = qty
                            elif sell_n > 0:
                                sell_reason = "TAKE_PROFIT"
                                detail = (
                                    f"역매공파 {tlabel} 분할 {sell_n}/{qty}주 "
                                    f"({current_price:,} ≥ {float(target):,.0f})"
                                )
                                ymgp_sell_qty = sell_n
                                await self._bump_ymgp_tp_stage(position.id, tp_stage + 1)
            except Exception as e:
                logger.debug(f"🛡️ [STOP_LOSS] 역매공파 청산 적용 오류: {e}")

            # 레거시·수급돌파·상따: 5분 EMA 이탈 SOFT (고정손절·트레일보다 먼저)
            # 상따 이탈/급락·돌파 구조 이탈 미발동 시에만 여기로 옴
            try:
                if (
                    not sell_reason
                    and self._uses_legacy_ema_exit(position)
                ):
                    ema_res = await self._eval_legacy_ema_exit(
                        position, int(current_price), s,
                    )
                    sk = (getattr(position, "strategy_key", None) or "").strip().lower()
                    strat_tag = (
                        "상따" if sk == "sangtta"
                        else ("돌파" if sk == "breakout" else "레거시")
                    )
                    if ema_res and ema_res.get("triggered"):
                        sell_reason = "STOP_LOSS"
                        detail = str(ema_res.get("detail") or "EMA 이탈 SOFT 청산")
                        logger.warning(
                            f"🛡️ [STOP_LOSS] {strat_tag} EMA SOFT - {position.stock_name}: "
                            f"{ema_res.get('consecutive')}/{ema_res.get('required_bars')}개 확정 5분봉"
                        )
                    elif ema_res and ema_res.get("below"):
                        log_activity(
                            "SELL",
                            f"{strat_tag} EMA SOFT 경고 {position.stock_name}: "
                            f"{ema_res.get('consecutive')}/{ema_res.get('required_bars')}개 확정 5분봉 "
                            f"(현재 {int(current_price):,} ≤ 선, EMA {float(ema_res.get('ema') or 0):,.0f}"
                            f" 이격>{float(ema_res.get('band_pct') if ema_res.get('band_pct') is not None else 1):g}%)",
                            "warn",
                            stock_code=position.stock_code,
                        )
            except Exception as e:
                logger.debug(f"🛡️ [STOP_LOSS] EMA 이탈 적용 오류: {e}")

            # 종가배팅: 2차 물타기 후 EMA15≤92 + 이격 확대 시 즉시 청산
            try:
                if not sell_reason and is_jongga and s:
                    dc_detail = await self._eval_jongga_ma_dc_exit(position, s)
                    if dc_detail:
                        sell_reason = "STOP_LOSS"
                        detail = f"종가배팅 DC+이격 확대: {dc_detail}"
                        logger.warning(
                            f"🛡️ [STOP_LOSS] 종가배팅 DC+이격 - {position.stock_name}: {dc_detail}"
                        )
            except Exception as e:
                logger.debug(f"🛡️ [STOP_LOSS] 종가배팅 DC+이격 적용 오류: {e}")

            # 장마감 청산은 구조·손절 규칙이 미발동일 때만 적용
            # breakout·ymgp·jongga는 오버나잇 허용이므로 MARKET_CLOSE 제외
            sk = (getattr(position, "strategy_key", None) or "").strip().lower()
            if (
                not sell_reason
                and sk not in ("breakout", "ymgp", "jongga", "fractal")
                and self._is_past_liquidation_time()
            ):
                sell_reason = "MARKET_CLOSE"
                detail = f"장마감 전 전량청산 ({getattr(s, 'liquidate_time', '15:10')}) | 손익 {profit_loss_rate:+.2f}%"
                logger.warning(f"🛡️ [STOP_LOSS] 장마감 청산 - {position.stock_name}: {profit_loss_rate:+.2f}%")

            # 1) 위로만 올라가는 손절선 (손절/수익잠금/트레일링 통합)
            eff_stop = None
            if not sell_reason:
                atr_stop_mult = self._num(s.atr_mult_stop)
                atr_trail_mult = self._num(s.atr_mult_trail)
                atr = None
                if atr_stop_mult or atr_trail_mult:
                    atr, _ = await self._resolve_position_atr(
                        position, s, allow_api=True,
                    )

                candidates = self._build_stop_candidates(
                    s, buy_price, peak, atr,
                    trailing_armed=trailing_armed,
                    trailing_floor_price=trailing_floor,
                    strategy_key=getattr(position, "strategy_key", None),
                )

                if candidates:
                    reason_eff, eff_stop, _ = max(candidates, key=lambda x: x[1])
                    if current_price <= eff_stop:
                        from utils.sell_reason_labels import classify_exit_reason

                        # 트레일·수익잠금은 익절 바닥/보호선 — 수익(+)이면 익절로 분류
                        sell_reason = classify_exit_reason(
                            reason_eff,
                            profit_loss=profit_loss,
                            profit_loss_rate=profit_loss_rate,
                        )
                        line_name = (
                            "익절선"
                            if sell_reason == "TAKE_PROFIT"
                            else ("매도선" if reason_eff in ("TRAILING", "PROFIT_LOCK") else "손절선")
                        )
                        detail = (
                            f"{reason_eff} 청산: 현재가 {current_price:,} ≤ {line_name} {eff_stop:,.0f} "
                            f"(고점 {peak:,}, 손익 {profit_loss_rate:+.2f}%)"
                        )
                        if reason_eff != sell_reason:
                            detail = f"{reason_eff}→{sell_reason} | {detail}"
                        logger.warning(
                            f"🛡️ [STOP_LOSS] {reason_eff}->{sell_reason} - "
                            f"{position.stock_name}: {profit_loss_rate:+.2f}%"
                        )

            # 고점/손절선 저장 (매도 안 해도 추적 유지)
            await self._update_position_tracking(position.id, peak, int(eff_stop) if eff_stop else None)

            if sell_reason and is_jongga and s and await self._should_defer_jongga_open_avg_down(
                position, int(current_price), sell_reason, s,
            ):
                msg = (
                    f"종가배팅 시초 물타기 대기 — 손절 보류 {position.stock_name} "
                    f"(현재 {int(current_price):,})"
                )
                logger.info(f"🛡️ [STOP_LOSS] {msg}")
                log_activity("SELL", msg, "info", stock_code=position.stock_code)
                return

            # 매도 실행
            if sell_reason:
                # 상따 HARD/SOFT·구조 이탈 등은 메커니즘상 STOP_LOSS로 잡히지만
                # 실현 손익이 +이면 결과 분류는 익절(TAKE_PROFIT)로 맞춘다.
                from utils.sell_reason_labels import classify_exit_reason

                classified = classify_exit_reason(
                    sell_reason,
                    profit_loss=profit_loss,
                    profit_loss_rate=profit_loss_rate,
                )
                if classified != sell_reason:
                    detail = (
                        f"{sell_reason}→{classified} | {detail}"
                        if detail
                        else f"{sell_reason}→{classified}"
                    )
                    logger.info(
                        f"🛡️ [STOP_LOSS] 사유 재분류 {position.stock_name}: "
                        f"{sell_reason}→{classified} (손익 {profit_loss_rate:+.2f}%)"
                    )
                    sell_reason = classified

                # PENDING/ORDERED 매도 주문이 이미 있으면,
                # 현재 sell_reason의 우선순위가 더 높더라도 먼저 '하위 사유 주문'을 취소해
                # 중복/불일치 sell_orders가 쌓이지 않게 합니다.
                if await self._has_any_pending_sell_order(position.id):
                    await self._prepare_sell(position.id, sell_reason)

                if await self._has_pending_sell_order(position.id, for_reason=sell_reason):
                    logger.debug(f"🛡️ [STOP_LOSS] 매도 대기 중 — {position.stock_name}, 추가 주문 생략")
                    return
                await self._execute_sell_order(
                    position, current_price, sell_reason, detail,
                    quantity=ymgp_sell_qty,
                )

        except Exception as e:
            logger.error(f"🛡️ [STOP_LOSS] 포지션 확인 오류 - {position.stock_name}: {e}")
    
    async def _get_current_price(self, stock_code: str) -> Optional[int]:
        """현재가 조회"""
        try:
            if not is_stop_loss_monitoring_session():
                logger.debug(f"🛡️ [STOP_LOSS] 모니터외 — 현재가 조회 생략: {stock_code}")
                return None
            logger.debug(f"🛡️ [STOP_LOSS] 현재가 조회 시도: {stock_code}")
            from utils.api_traffic_guard import APIPriority
            current_price = await self.kiwoom_api.get_current_price(
                stock_code,
                priority=APIPriority.CRITICAL,
                allow_off_hours=not is_krx_session(),
            )
            if current_price:
                logger.debug(f"🛡️ [STOP_LOSS] 현재가 조회 성공: {stock_code} = {current_price:,}원")
            else:
                logger.debug(
                    f"🛡️ [STOP_LOSS] 현재가 없음 — {stock_code} (API 제한·장외·토큰)"
                )
            return current_price
        except Exception as e:
            logger.error(f"🛡️ [STOP_LOSS] 현재가 조회 예외 발생: {stock_code} - {e}")
            import traceback
            logger.error(f"🛡️ [STOP_LOSS] 스택 트레이스: {traceback.format_exc()}")
            return None
    
    async def _update_position_price(self, position_id: int, current_price: int, profit_loss: int, profit_loss_rate: float):
        """포지션 현재가 및 손익 업데이트"""
        try:
            for db in get_db():
                session: Session = db
                position = session.query(Position).filter(Position.id == position_id).first()
                if position:
                    position.current_price = current_price
                    position.current_profit_loss = profit_loss
                    position.current_profit_loss_rate = profit_loss_rate
                    position.last_monitored = utc_now_naive()
                    session.commit()
                    logger.debug(f"🛡️ [STOP_LOSS] 포지션 업데이트 - {position.stock_name}: {profit_loss_rate:.2f}%")
                break
        except Exception as e:
            logger.error(f"🛡️ [STOP_LOSS] 포지션 업데이트 오류: {e}")

    async def _recover_sell_after_qty_shortage(
        self,
        position: Position,
        sell_order_id: int,
        sell_reason: str,
        error_msg: str,
        *,
        requested_qty: Optional[int] = None,
        sell_price: Optional[int] = None,
    ) -> bool:
        """800033 등 매도가능수량 부족 — 잔고 0이면 청산 확정, 잔량 있으면 잔량으로 1회 재주문."""
        try:
            self._sell_qty_shortage_cooldown[position.id] = (
                time.monotonic() + self._sell_qty_shortage_cooldown_sec
            )
            account_number = (
                Config.KIWOOM_MOCK_ACCOUNT_NUMBER
                if Config.KIWOOM_USE_MOCK_ACCOUNT
                else Config.KIWOOM_ACCOUNT_NUMBER
            )
            balance = await self.kiwoom_api.get_account_balance(
                account_number, force_refresh=True,
            )
            # 800033 직후 실제 조회가 실패하면 stale 잔고로 재주문하지 않는다.
            if not balance or balance.get("_error") or balance.get("_stale"):
                await self._update_sell_order_status(sell_order_id, "FAILED", error_msg)
                return True
            holdings = self._holdings_qty_map(balance)
            sellable_map = self._holdings_sellable_map(balance)
            code = KiwoomAPI.normalize_stock_code(position.stock_code or "")
            acct_qty = int(holdings.get(code, 0) or 0)
            sellable_field = sellable_map.get(code)
            unfilled_items, unfilled_ok = await self._fetch_unfilled_sells(force=True)
            locked = self._open_sell_locked_qty(code, unfilled_items) if unfilled_ok else 0
            sellable = effective_sellable_qty(acct_qty, sellable_field, locked)

            if acct_qty > 0:
                req = int(requested_qty or 0) or int(position.buy_quantity or 0)
                if (unfilled_ok and locked > 0) or sellable <= 0:
                    logger.warning(
                        f"🛡️ [STOP_LOSS] 매도가능수량 부족 — 재주문 생략 "
                        f"{position.stock_name} (보유 {acct_qty}·가능 {sellable}·잠금 {locked})"
                    )
                    try:
                        for db in get_db():
                            session: Session = db
                            pos = session.query(Position).filter(Position.id == position.id).first()
                            if pos and int(pos.buy_quantity or 0) != acct_qty:
                                pos.buy_quantity = acct_qty
                            session.commit()
                            break
                    except Exception as e:
                        logger.debug(f"🛡️ [STOP_LOSS] 800033 수량 동기화 실패: {e}")
                    log_activity(
                        "SELL",
                        f"매도 실패 {position.stock_name}: {error_msg} "
                        f"(보유 {acct_qty}·매도가능 {sellable}·미체결잠금 {locked})",
                        "warn",
                        stock_code=position.stock_code,
                        reason=sell_reason,
                    )
                    await self._update_sell_order_status(sell_order_id, "FAILED", error_msg)
                    position.buy_quantity = acct_qty
                    return True

                retry_qty = min(sellable, req) if req > 0 else sellable
                try:
                    for db in get_db():
                        session: Session = db
                        pos = session.query(Position).filter(Position.id == position.id).first()
                        sell = session.query(SellOrder).filter(SellOrder.id == sell_order_id).first()
                        if pos and int(pos.buy_quantity or 0) != acct_qty:
                            pos.buy_quantity = acct_qty
                        if sell and retry_qty > 0:
                            sell.sell_quantity = retry_qty
                            px = int(sell_price or sell.sell_price or pos.current_price or pos.buy_price or 0)
                            sell.sell_amount = px * retry_qty
                        session.commit()
                        break
                except Exception as e:
                    logger.debug(f"🛡️ [STOP_LOSS] 800033 수량 동기화 실패: {e}")

                if retry_qty > 0 and retry_qty < req:
                    logger.warning(
                        f"🛡️ [STOP_LOSS] 매도가능수량 부족 → 매도가능 {retry_qty}주로 재주문 "
                        f"— {position.stock_name} (요청 {req}주)"
                    )
                    if is_krx_session():
                        retry_price, retry_type, retry_stex = 0, "3", "KRX"
                    else:
                        retry_price = int(sell_price or 0)
                        retry_type, retry_stex = "0", "SOR"
                        if retry_price <= 0:
                            await self._update_sell_order_status(
                                sell_order_id, "FAILED", error_msg,
                            )
                            return True
                    result = await self.kiwoom_api.place_sell_order(
                        stock_code=position.stock_code,
                        quantity=retry_qty,
                        price=retry_price,
                        order_type=retry_type,
                        dmst_stex_tp=retry_stex,
                    )
                    if result.get("success"):
                        await self._update_sell_order_status(
                            sell_order_id, "ORDERED", result.get("order_id", ""),
                        )
                        log_activity(
                            "SELL",
                            f"매도 재주문(잔량) — {position.stock_name} {retry_qty}주",
                            "info",
                            stock_code=position.stock_code,
                            reason=sell_reason,
                        )
                        position.buy_quantity = acct_qty
                        return True

                logger.warning(
                    f"🛡️ [STOP_LOSS] 매도가능수량 부족이지만 계좌 잔량 {acct_qty}주 "
                    f"— {position.stock_name} (DB {position.buy_quantity}주)"
                )
                log_activity(
                    "SELL",
                    f"매도 실패 {position.stock_name}: {error_msg} (계좌 잔량 {acct_qty}주)",
                    "warn",
                    stock_code=position.stock_code,
                    reason=sell_reason,
                )
                await self._update_sell_order_status(sell_order_id, "FAILED", error_msg)
                position.buy_quantity = acct_qty
                return True

            if unfilled_ok and locked > 0:
                logger.warning(
                    f"🛡️ [STOP_LOSS] 잔고0이지만 미체결 매도 {locked}주 — 청산 보류 "
                    f"{position.stock_name}"
                )
                await self._update_sell_order_status(sell_order_id, "FAILED", error_msg)
                return True
            if not unfilled_ok:
                logger.warning(
                    f"🛡️ [STOP_LOSS] 잔고0·미체결 미확인 — 청산 보류 {position.stock_name}"
                )
                await self._update_sell_order_status(sell_order_id, "FAILED", error_msg)
                return True

            for db in get_db():
                session: Session = db
                sell = session.query(SellOrder).filter(SellOrder.id == sell_order_id).first()
                pos = session.query(Position).filter(Position.id == position.id).first()
                if not sell or not pos:
                    break
                note = f"이미 청산됨(잔고0) · {error_msg}"
                if sell.sell_reason_detail:
                    sell.sell_reason_detail = f"{sell.sell_reason_detail} · {note}"[:200]
                else:
                    sell.sell_reason_detail = note[:200]
                self._finalize_sell_in_session(session, sell, pos)
                session.commit()
                self._sangtta_soft_counters.pop(pos.id, None)
                self._breakout_soft_counters.pop(pos.id, None)
                self._legacy_ema_state.pop(pos.id, None)
                self._account_missing_strikes.pop(pos.id, None)
                log_activity(
                    "SELL",
                    f"매도 확정(중복주문·잔고0) — {pos.stock_name} {sell.sell_quantity}주"
                    f"{_sell_price_tag(sell, pos)} ({_sell_reason_display(sell_reason, sell)})",
                    "info",
                    stock_code=pos.stock_code,
                    reason=sell_reason,
                )
                logger.info(
                    f"🛡️ [STOP_LOSS] 800033 복구 — 이미 청산으로 확정: {pos.stock_name}"
                )
                snap = sell_fill_snapshot(sell, pos)
                asyncio.create_task(notify_sell_filled_async(snap, remaining_qty=None))
                break
            return True
        except Exception as e:
            logger.error(f"🛡️ [STOP_LOSS] 매도가능수량 부족 복구 오류: {e}")
            return False
    
    async def create_position_from_buy_signal(self, signal_id: int, buy_price: int, buy_quantity: int, buy_order_id: str = ""):
        """매수 신호로부터 포지션 생성"""
        from core.models import PendingBuySignal
        from api.kiwoom_api import KiwoomAPI

        position = None
        try:
            await self._load_auto_trade_settings()
            s = self.auto_trade_settings
            signal = None
            for db in get_db():
                session: Session = db
                signal = session.query(PendingBuySignal).filter(PendingBuySignal.id == signal_id).first()
                break
            if not signal:
                logger.error(f"🛡️ [STOP_LOSS] 포지션 생성 — 신호 없음 id={signal_id}")
                return None

            code = KiwoomAPI.normalize_stock_code(signal.stock_code)
            signal_meta = (
                signal.additional_data
                if isinstance(getattr(signal, "additional_data", None), dict)
                else {}
            )
            strategy_key = str(signal_meta.get("strategy") or "").strip().lower() or None
            strategy_stop_loss_rate = self.strategy_stop_loss_rate(s, strategy_key)
            buy_atr, buy_atr_period = await self._snapshot_buy_atr(code, s)

            for db in get_db():
                session: Session = db
                existing = session.query(Position).filter(
                    Position.stock_code == code,
                    Position.status == "HOLDING",
                    Position.account_mode == get_account_mode(),
                ).first()
                if existing:
                    old_qty = existing.buy_quantity or 0
                    old_amt = existing.buy_amount or (existing.buy_price * old_qty)
                    new_qty = old_qty + buy_quantity
                    new_amt = old_amt + buy_price * buy_quantity
                    existing.buy_quantity = new_qty
                    existing.buy_price = new_amt // new_qty if new_qty else existing.buy_price
                    existing.buy_amount = new_amt
                    if buy_order_id:
                        existing.buy_order_id = buy_order_id
                    if signal.id and not existing.signal_id:
                        existing.signal_id = signal.id
                    if (signal_meta.get("strategy") or "").strip().lower() == "ymgp":
                        existing.strategy_key = "ymgp"
                        leg = int(signal_meta.get("entry_leg") or signal_meta.get("ymgp_entry_leg") or 2)
                        existing.ymgp_entry_leg = max(int(getattr(existing, "ymgp_entry_leg", None) or 1), leg)
                        for attr, key in (
                            ("ymgp_ref_high", "ymgp_ref_high"),
                            ("ymgp_ref_low", "ymgp_ref_low"),
                            ("ymgp_ref_open", "ymgp_ref_open"),
                        ):
                            val = signal_meta.get(key)
                            if val and not getattr(existing, attr, None):
                                try:
                                    setattr(existing, attr, int(val))
                                except (TypeError, ValueError):
                                    pass
                    session.commit()
                    session.refresh(existing)
                    logger.info(
                        f"🛡️ [STOP_LOSS] 기존 HOLDING에 매수 반영 — {signal.stock_name}: "
                        f"+{buy_quantity}주 @ {buy_price:,}원 (포지션 #{existing.id})"
                    )
                    return existing

                ref = signal_meta.get("ymgp_ref") if isinstance(signal_meta.get("ymgp_ref"), dict) else {}
                position = Position(
                    stock_code=code,
                    stock_name=signal.stock_name,
                    buy_price=buy_price,
                    buy_quantity=buy_quantity,
                    order_quantity=buy_quantity,
                    buy_amount=buy_price * buy_quantity,
                    buy_order_id=buy_order_id,
                    stop_loss_rate=(
                        strategy_stop_loss_rate
                        if strategy_stop_loss_rate is not None
                        else 5.0
                    ),
                    take_profit_rate=s.take_profit_rate if s else 10.0,
                    condition_id=signal.condition_id,
                    signal_id=signal.id,
                    status="HOLDING",
                    # 전략 키를 신호의 additional_data.strategy에서 복사 (예: "sangtta")
                    strategy_key=strategy_key,
                    account_mode=get_account_mode(),
                    breakout_level_kind=signal_meta.get("level_kind"),
                    breakout_level_price=(
                        int(signal_meta.get("breakout_level_price") or signal_meta.get("level_price") or 0)
                        or None
                    ),
                    ymgp_ref_high=(
                        int(signal_meta.get("ymgp_ref_high") or ref.get("high") or 0) or None
                    ),
                    ymgp_ref_low=(
                        int(signal_meta.get("ymgp_ref_low") or ref.get("low") or 0) or None
                    ),
                    ymgp_ref_open=(
                        int(signal_meta.get("ymgp_ref_open") or ref.get("open") or 0) or None
                    ),
                    ymgp_entry_leg=int(signal_meta.get("entry_leg") or signal_meta.get("ymgp_entry_leg") or 1),
                    ymgp_tp_stage=0,
                    peak_price=buy_price,
                    buy_atr=buy_atr,
                    buy_atr_period=buy_atr_period,
                )
                if str(signal_meta.get("strategy") or "").strip().lower() == "fractal":
                    stop_px = int(signal_meta.get("stop_price") or 0) or None
                    tp_px = int(signal_meta.get("take_profit_price") or 0) or None
                    position.stop_loss_price = stop_px
                    position.take_profit_price = tp_px
                    if stop_px and buy_price:
                        position.stop_loss_rate = round(
                            abs(buy_price - stop_px) / buy_price * 100.0, 4
                        )
                    if tp_px and buy_price:
                        position.take_profit_rate = round(
                            abs(tp_px - buy_price) / buy_price * 100.0, 4
                        )
                if strategy_key == "rwm_bowl":
                    stop_px = int(signal_meta.get("stop_price") or 0) or None
                    position.stop_loss_price = stop_px
                    position.take_profit_price = None
                    if stop_px and buy_price:
                        position.stop_loss_rate = round(
                            abs(buy_price - stop_px) / buy_price * 100.0, 4
                        )
                if str(signal_meta.get("strategy") or "").strip().lower() == "ma1592":
                    stop_px = int(signal_meta.get("stop_price") or signal_meta.get("suggested_stop") or 0) or None
                    prev_h = int(signal_meta.get("prev_high") or 0) or None
                    position.stop_loss_price = stop_px
                    # 전고 반익절 비활성: take_profit_price / ymgp_tp_stage 미사용
                    position.take_profit_price = None
                    position.breakout_level_price = prev_h
                    position.trailing_armed = False
                    if stop_px and buy_price:
                        position.stop_loss_rate = round(
                            abs(buy_price - stop_px) / buy_price * 100.0, 4
                        )
                    position.take_profit_rate = None
                    try:
                        from utils.ma1592 import get_universe_store
                        from utils.datetime_kst import now_kst
                        leg = int(
                            signal_meta.get("entry_leg")
                            or signal_meta.get("ma1592_entry_leg")
                            or 1
                        )
                        planned = int(signal_meta.get("planned_qty") or 0)
                        fields = {
                            "entry_price": int(buy_price or 0),
                            "tp1_price": 0,
                            "tp1_filled": False,
                            "impulse_seen": False,
                            "prev_high": int(prev_h or 0),
                            "entry_leg": max(leg, 1),
                        }
                        if planned > 0:
                            fields["planned_qty"] = planned
                        if leg >= 2:
                            fields["leg2_at"] = now_kst().isoformat(timespec="seconds")
                        get_universe_store().set_state(
                            code,
                            "MANAGE_FULL",
                            **fields,
                        )
                    except Exception as e:
                        logger.debug(f"🛡️ [STOP_LOSS] MA1592 장부 MANAGE 전환 실패: {e}")
                session.add(position)
                session.commit()
                session.refresh(position)
                if buy_atr:
                    logger.info(
                        f"🛡️ [STOP_LOSS] 포지션 생성 - {signal.stock_name}: "
                        f"{buy_quantity}주 @ {buy_price:,}원 · ATR {buy_atr:,.0f}({buy_atr_period}일)"
                    )
                else:
                    logger.info(f"🛡️ [STOP_LOSS] 포지션 생성 - {signal.stock_name}: {buy_quantity}주 @ {buy_price:,}원")
                break
            return position
        except Exception as e:
            logger.error(f"🛡️ [STOP_LOSS] 포지션 생성 오류: {e}")
            raise
    
    async def get_monitoring_status(self) -> Dict:
        """모니터링 상태 조회"""
        try:
            # 활성 포지션 수 조회
            active_positions = await self._get_active_positions()
            
            # 최근 매도 주문 조회
            recent_sell_orders = []
            for db in get_db():
                session: Session = db
                recent_sell_orders = session.query(SellOrder).order_by(
                    SellOrder.created_at.desc()
                ).limit(10).all()
                break
            
            settings = self._settings_for_session()
            buy_window = (
                linked_trading_session_window_str(settings) if settings else None
            )
            sl_window = stop_loss_monitoring_window_str()
            status = {
                "is_running": self.is_running,
                "monitoring_active": self.is_monitoring_active(),
                "monitoring_loop_alive": self.monitoring_task_running(),
                "monitoring_interval": self.monitoring_interval,
                "linked_session_window": buy_window,
                "session_window": sl_window,
                "stop_loss_session_window": sl_window,
                "trade_start_time": settings.trade_start_time if settings else None,
                "trade_end_time": settings.trade_end_time if settings else None,
                "in_linked_session": in_linked_trading_session(settings),
                "in_stop_loss_session": is_stop_loss_monitoring_session(settings),
                "auto_trade_settings_loaded": self.auto_trade_settings is not None,
                "auto_trade_enabled": self.auto_trade_settings.is_enabled if self.auto_trade_settings else False,
                "stop_loss_rate": self.auto_trade_settings.stop_loss_rate if self.auto_trade_settings else 0,
                "take_profit_rate": self.auto_trade_settings.take_profit_rate if self.auto_trade_settings else 0,
                "active_positions_count": len(active_positions),
                "recent_sell_orders": [
                    {
                        "id": order.id,
                        "stock_name": order.stock_name,
                        "sell_reason": order.sell_reason,
                        "profit_loss_rate": order.profit_loss_rate,
                        "created_at": order.created_at.isoformat() if order.created_at else None,
                        "status": order.status
                    }
                    for order in recent_sell_orders
                ]
            }
            
            return status
        except Exception as e:
            logger.error(f"🛡️ [STOP_LOSS] 모니터링 상태 조회 오류: {e}")
            return {"error": str(e)}


stop_loss_manager = StopLossManager()