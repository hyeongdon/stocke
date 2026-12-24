import logging
import asyncio
import math
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional
from sqlalchemy.orm import Session

from api.kiwoom_api import KiwoomAPI
from core.models import (
    PendingBuySignal,
    get_db,
    AutoTradeCondition,
    AutoTradeSettings,
    Position,
    SellOrder,
    get_auto_trade_settings_row,
)
from managers.stop_loss_manager import stop_loss_manager
from core.config import Config, get_account_mode
from utils.debug_tracer import debug_tracer
from utils.auto_trade_engine import (
    auto_trade_engines_allowed,
    cap_buy_amount_by_cash,
    cash_reserve_pct,
    check_daily_limits,
    check_entry_gate,
    classify_breakout_wait_kind,
    compute_buy_amount,
    compute_investable_cash,
    compute_quantity,
    count_open_position_slots,
    effective_min_change_rate,
    evaluate_gate_pack,
    get_auto_trade_settings_sync,
    has_buy_conditions,
    allows_new_buy,
    allows_strategy_new_buy,
    is_breakout_watching_reason,
    is_max_concurrent_positions_reached,
    max_concurrent_positions_limit,
    buy_order_route,
    parse_signal_meta,
    buy_price_skip_reason,
    passes_buy_price_conditions,
)
from managers.signal_manager import signal_manager
from utils.market_hours import linked_trading_session_window_str
from utils.auto_trade_activity_log import log_activity
from utils.datetime_kst import KST, as_kst, utc_now_naive
from utils import engine_heartbeat
from notifications.trade_alert import notify_buy_async, notify_buy_slot_blocked_async
from managers.buy_watching import WatchingSignalsMixin
from managers.buy_validation import BuyValidationMixin
from managers.buy_fill import BuyFillMixin

logger = logging.getLogger(__name__)

# 일시 장애(잔고/시세/슬롯) — 즉시 FAILED 하지 않고 재시도·PENDING 보류
_TRANSIENT_BUY_REASON_MARKERS = (
    "계좌 정보 조회 실패",
    "현재가 조회 실패",
    "API 호출 제한",
    "슬롯 대기",
    "rate_limit",
    "토큰",
    "timeout",
    "타임아웃",
    "MA20 유예",  # 돌파 후 MA20 상회 유예창 대기 — FAILED 아님
    "진입 확인 대기",  # HARD/SOFT/HOLD 미충족 대기
)
_MAX_TRANSIENT_DEFER = 5  # 인프로세스 재시도 소진 후 PENDING 보류 횟수


class BuyOrderExecutor(WatchingSignalsMixin, BuyValidationMixin, BuyFillMixin):
    """매수 주문 실행기 - 별도 프로세스에서 매수 주문 처리"""
    
    def __init__(self):
        self.kiwoom_api = KiwoomAPI()
        self.is_running = False
        self.max_retry_attempts = 3  # 최대 재시도 횟수
        self.retry_delay_seconds = 30  # 재시도 간격 (초)
        
        # 자동매매 설정 (DB에서 동적으로 로드)
        self.auto_trade_settings = None
        
        # 손절/익절 모니터링 (전역 싱글톤)
        self.stop_loss_manager = stop_loss_manager

    @staticmethod
    def _poll_interval(settings: Optional[AutoTradeSettings]) -> int:
        """설정된 처리 주기를 허용 범위 안의 초 단위 값으로 반환한다."""
        try:
            interval = int(getattr(settings, "scan_interval_sec", None) or 60)
        except (TypeError, ValueError):
            interval = 60
        return max(15, min(600, interval))

    @staticmethod
    def _is_transient_buy_failure(reason: str, *, retryable_flag: bool = False) -> bool:
        if retryable_flag:
            return True
        if not reason:
            return False
        lower = reason.lower()
        return any(m.lower() in lower for m in _TRANSIENT_BUY_REASON_MARKERS)

    async def _handle_signal_failure(
        self,
        signal: Optional[PendingBuySignal],
        reason: str,
    ) -> None:
        """일시 장애와 영구 실패를 동일한 규칙으로 처리한다."""
        if signal is None:
            return
        if self._is_transient_buy_failure(reason):
            await self._defer_transient_failure(signal.id, reason)
            return
        await self._update_signal_status(signal.id, "FAILED", reason)

    @staticmethod
    def _buy_sizing_price(current_price: int, settings: Optional[AutoTradeSettings]) -> int:
        """시장가 매수는 가격 상승 여유를 반영해 주문 수량을 보수적으로 계산한다."""
        if current_price <= 0:
            return 0
        order_price, order_type, _stex = buy_order_route(settings, current_price) if settings else (0, "3", "KRX")
        if order_type != "3":
            return current_price
        try:
            buffer_pct = float(Config.MARKET_BUY_PRICE_BUFFER_PCT)
        except (TypeError, ValueError):
            buffer_pct = 3.0
        buffer_pct = min(20.0, max(0.0, buffer_pct))
        return max(current_price, math.ceil(current_price * (1.0 + buffer_pct / 100.0)))

    def invalidate_settings_cache(self) -> None:
        self.auto_trade_settings = None

    def is_session_active(self) -> bool:
        if not self.is_running:
            return False
        settings = get_auto_trade_settings_sync()
        if not settings or not settings.is_enabled:
            return False
        allowed, _ = auto_trade_engines_allowed()
        return allowed

    def get_status(self) -> Dict:
        active = self.is_session_active()
        settings = get_auto_trade_settings_sync()
        window = linked_trading_session_window_str(settings) if settings else None
        return {
            "is_running": self.is_running,
            "is_active": active,
            "session_window": window,
            "trade_start_time": settings.trade_start_time if settings else None,
            "trade_end_time": settings.trade_end_time if settings else None,
            "scan_interval_sec": self._poll_interval(settings),
            "max_invest_amount": (
                settings.max_invest_amount if settings else 0
            ),
            "max_retry_attempts": self.max_retry_attempts,
        }
        
    async def start_processing(self):
        """매수 주문 처리 시작"""
        logger.info("💰 [BUY_EXECUTOR] 매수 주문 처리기 시작")
        poll0 = self._poll_interval(get_auto_trade_settings_sync())
        log_activity("BUY", f"매수 실행기 시작 ({poll0}초 주기)", "info")
        self.is_running = True
        
        try:
            while self.is_running:
                engine_heartbeat.beat(engine_heartbeat.BUY_EXECUTOR)
                try:
                    # 자동매매 설정 로드
                    await self._load_auto_trade_settings()

                    # 자동매매가 활성화된 경우에만 처리
                    if self.auto_trade_settings and self.auto_trade_settings.is_enabled:
                        allowed, off_reason = auto_trade_engines_allowed()
                        if not allowed:
                            logger.debug(f"💰 [BUY_EXECUTOR] {off_reason} — 신호 처리 건너뜀")
                        else:
                            # PENDING 매수를 WATCHING 재평가보다 먼저 — 관측 차트 호출에
                            # API 슬롯이 소진되어 계좌조회/주문이 밀리지 않게 한다.
                            await self._process_pending_signals()
                            await self._process_watching_signals()
                    else:
                        logger.debug("💰 [BUY_EXECUTOR] 자동매매 비활성화 상태 - 신호 처리 건너뜀")
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    # sqlite 'database is locked' 등 일시 오류로 루프가 죽으면 PENDING 신호가 방치된다
                    logger.error(f"💰 [BUY_EXECUTOR] 처리 중 오류 (다음 주기 재시도): {e}")

                engine_heartbeat.beat(engine_heartbeat.BUY_EXECUTOR, "대기")
                await asyncio.sleep(self._poll_interval(self.auto_trade_settings))
        except Exception as e:
            logger.error(f"💰 [BUY_EXECUTOR] 처리 중 오류: {e}")
        finally:
            self.is_running = False
            logger.info("💰 [BUY_EXECUTOR] 매수 주문 처리기 종료")
    
    async def stop_processing(self):
        """매수 주문 처리 중지"""
        logger.info("💰 [BUY_EXECUTOR] 매수 주문 처리기 중지 요청")
        log_activity("BUY", "매수 실행기 중지", "warn")
        self.is_running = False
    
    async def _load_auto_trade_settings(self):
        """자동매매 설정 로드"""
        try:
            for db in get_db():
                session: Session = db
                settings = get_auto_trade_settings_row(session)
                if settings:
                    self.auto_trade_settings = settings
                    logger.debug(f"💰 [BUY_EXECUTOR] 자동매매 설정 로드: 활성화={settings.is_enabled}, 최대투자={settings.max_invest_amount:,}원, 손절={settings.stop_loss_rate}%, 익절={settings.take_profit_rate}%")
                else:
                    logger.warning("💰 [BUY_EXECUTOR] 자동매매 설정이 없습니다.")
                break
        except Exception as e:
            logger.error(f"💰 [BUY_EXECUTOR] 자동매매 설정 로드 오류: {e}")

    @debug_tracer.trace_async(component="BUY_EXECUTOR")
    async def _process_pending_signals(self):
        """대기 중인 매수 신호들 처리"""
        try:
            debug_tracer.log_checkpoint("PENDING 신호 조회 시작", "BUY_EXECUTOR")
            
            # PENDING 상태인 신호들 조회
            pending_signals = await self._get_pending_signals()
            
            debug_tracer.log_checkpoint(f"조회된 신호 개수: {len(pending_signals)}", "BUY_EXECUTOR")
            
            if not pending_signals:
                return
            
            logger.info(f"💰 [BUY_EXECUTOR] 처리할 신호 {len(pending_signals)}개 발견")
            log_activity("BUY", f"대기 신호 {len(pending_signals)}건 처리 시작", "info")
            
            for idx, signal in enumerate(pending_signals, 1):
                engine_heartbeat.beat(engine_heartbeat.BUY_EXECUTOR, "신호처리")
                try:
                    debug_tracer.log_checkpoint(f"[{idx}/{len(pending_signals)}] 신호 처리 시작: {signal.stock_name}({signal.stock_code})", "BUY_EXECUTOR")
                    await self._process_single_signal(signal)
                except Exception as e:
                    logger.error(f"💰 [BUY_EXECUTOR] 신호 처리 오류 (ID: {signal.id}): {e}")
                    await self._handle_signal_failure(signal, str(e))
                
                # API 제한을 고려한 대기 (키움 제한: 1분당 20회)
                debug_tracer.log_checkpoint(f"[{idx}/{len(pending_signals)}] 신호 처리 완료, 5초 대기", "BUY_EXECUTOR")
                await asyncio.sleep(5)
                
        except Exception as e:
            logger.error(f"💰 [BUY_EXECUTOR] 대기 신호 처리 중 오류: {e}")
    
    async def _get_pending_signals(self) -> List[PendingBuySignal]:
        """PENDING 상태인 신호들 조회"""
        signals = []
        for db in get_db():
            try:
                session: Session = db
                signals = session.query(PendingBuySignal).filter(
                    PendingBuySignal.status == "PENDING"
                ).order_by(PendingBuySignal.detected_at.asc()).all()
                signals = [
                    signal for signal in signals
                    if getattr(signal, "account_mode", None) in (None, get_account_mode())
                ]
                break
            except Exception as e:
                logger.error(f"💰 [BUY_EXECUTOR] 신호 조회 오류: {e}")
                continue
        
        return signals
    
    async def _mark_signal_processing(self, signal: PendingBuySignal) -> None:
        """신호를 처리 중 상태로 전환해 중복 주문을 방지한다."""
        debug_tracer.log_checkpoint("상태 변경: PROCESSING", "BUY_EXECUTOR")
        await self._update_signal_status(signal.id, "PROCESSING")

    @debug_tracer.trace_async(component="BUY_EXECUTOR")
    async def _process_single_signal(self, signal: PendingBuySignal):
        """단일 신호 처리"""
        logger.info(f"💰 [BUY_EXECUTOR] 신호 처리 시작 - {signal.stock_name}({signal.stock_code})")
        
        try:
            if getattr(signal, "account_mode", None) not in (None, get_account_mode()):
                logger.warning(
                    "💰 [BUY_EXECUTOR] 다른 계좌 모드 신호 건너뜀 - %s",
                    signal.stock_code,
                )
                return
            await self._mark_signal_processing(signal)

            validation_result = None
            current_price = None
            for attempt in range(self.max_retry_attempts):
                debug_tracer.log_checkpoint(
                    f"1단계: 매수 전 검증 시작 ({attempt + 1}/{self.max_retry_attempts})",
                    "BUY_EXECUTOR",
                )
                validation_result = await self._validate_buy_conditions(signal)
                debug_tracer.log_checkpoint(f"1단계 결과: {validation_result}", "BUY_EXECUTOR")

                if not validation_result.get("valid"):
                    reason = validation_result.get("reason") or "매수 조건 미충족"
                    retryable = self._is_transient_buy_failure(
                        reason, retryable_flag=bool(validation_result.get("retryable")),
                    )
                    logger.warning(
                        f"💰 [BUY_EXECUTOR] 매수 조건 미충족 - {signal.stock_name}: {reason}"
                        f" (시도 {attempt + 1}/{self.max_retry_attempts}"
                        f"{', 재시도 예정' if retryable and attempt < self.max_retry_attempts - 1 else ''})"
                    )
                    log_activity(
                        "BUY",
                        f"검증 실패 {signal.stock_name}: {reason}",
                        "warn",
                        stock_code=signal.stock_code,
                    )
                    if retryable and attempt < self.max_retry_attempts - 1:
                        await asyncio.sleep(self.retry_delay_seconds)
                        continue
                    await self._handle_signal_failure(signal, reason)
                    return

                debug_tracer.log_checkpoint("2단계: 현재가 조회 시작", "BUY_EXECUTOR")
                current_price = await self._get_current_price(signal.stock_code)
                debug_tracer.log_checkpoint(
                    f"2단계 결과: 현재가={current_price:,}원" if current_price else "2단계 결과: 실패",
                    "BUY_EXECUTOR",
                )
                if not current_price:
                    reason = "현재가 조회 실패"
                    logger.error(
                        f"💰 [BUY_EXECUTOR] {reason} - {signal.stock_name} "
                        f"(시도 {attempt + 1}/{self.max_retry_attempts})"
                    )
                    log_activity(
                        "BUY",
                        f"{reason} {signal.stock_name}({signal.stock_code})",
                        "warn",
                        stock_code=signal.stock_code,
                    )
                    if attempt < self.max_retry_attempts - 1:
                        await asyncio.sleep(self.retry_delay_seconds)
                        continue
                    await self._handle_signal_failure(signal, reason)
                    return
                break

            meta = parse_signal_meta(signal)
            gate_failure = await self._evaluate_pre_order_gate(signal, meta, current_price)
            if gate_failure:
                logger.warning(
                    f"💰 [BUY_EXECUTOR] 주문 직전 게이트 실패 - {signal.stock_name}: {gate_failure}"
                )
                log_activity(
                    "BUY",
                    f"게이트 실패 {signal.stock_name}: {gate_failure}",
                    "warn",
                    stock_code=signal.stock_code,
                )
                if any(k in (gate_failure or "") for k in ("유예", "진입 확인 대기", "HOLD 대기", "프랙탈 대기")):
                    await self._defer_transient_failure(signal.id, gate_failure)
                    return
                await self._update_signal_status(signal.id, "FAILED", gate_failure)
                return
            
            debug_tracer.log_checkpoint("3단계: 매수 수량 계산 시작", "BUY_EXECUTOR")
            is_add_buy = bool(meta.get("is_add_buy"))
            qty_detail: Dict = {}
            # 확인 매수는 현재가보다 지정가가 높아도 현금 한도를 넘지 않게 한다.
            limit = int(meta.get("ladder_fok_limit") or 0) if meta.get("strategy") == "rsi_ladder" else 0
            quantity, buy_amount = await self._calculate_buy_quantity(
                signal.stock_code,
                max(current_price, limit),
                change_rate=meta.get("change_rate"),
                is_add_buy=is_add_buy,
                strategy_key=meta.get("strategy"),
                entry_leg=int(
                    meta.get("entry_leg")
                    or meta.get("jongga_entry_leg")
                    or meta.get("ymgp_entry_leg")
                    or 1
                ),
                stop_price=int(meta.get("stop_price") or 0) or None,
                suggested_qty=int(meta.get("suggested_qty") or 0) or None,
                detail=qty_detail,
            )
            debug_tracer.log_checkpoint(f"3단계 결과: 수량={quantity}주, 총액={current_price*quantity:,}원", "BUY_EXECUTOR")
            
            if quantity < 1:
                kind = "추가매수" if is_add_buy else "매수"
                if buy_amount <= 0:
                    reason = f"매수 가능 금액 없음 (예산 {buy_amount:,}원)"
                    # 잔고 조회 실패가 수량 단계에서 다시 나면 일시 장애로 보류
                    acct = await self._get_account_info()
                    if not acct:
                        reason = "계좌 정보 조회 실패"
                        await self._defer_transient_failure(signal.id, reason)
                        return
                elif current_price and current_price > 0:
                    sizing_price = int(qty_detail.get("sizing_price") or current_price)
                    one_share = f"1주 {sizing_price:,}원"
                    if sizing_price > current_price:
                        one_share += f"(현재가 {current_price:,}원+시장가 여유)"
                    leg = int(qty_detail.get("jongga_leg") or 0)
                    if qty_detail.get("jongga_split") and leg > 0:
                        total = int(qty_detail.get("jongga_total") or 0)
                        reason = (
                            f"{leg}차 분할 예산 부족 "
                            f"({leg}차 예산 {buy_amount:,}원 · 전체 예산 {total:,}원 < {one_share})"
                            if leg == 1 else
                            f"{leg}차 분할 예산 부족 ({leg}차 예산 {buy_amount:,}원 < {one_share})"
                        )
                    else:
                        reason = f"{kind} 예산 부족 (예산 {buy_amount:,}원 < {one_share})"
                else:
                    reason = f"현재가 없음 — {kind} 수량 산출 불가"
                logger.warning(f"💰 [BUY_EXECUTOR] {signal.stock_name}: {reason}")
                log_activity(
                    "BUY",
                    f"{signal.stock_name}({signal.stock_code}): {reason}",
                    "warn",
                    stock_code=signal.stock_code,
                )
                await self._handle_signal_failure(signal, reason)
                return
            
            # 4. 매수 주문 실행 (재시도 포함)
            debug_tracer.log_checkpoint(f"4단계: 매수 주문 실행 (가격={current_price:,}원, 수량={quantity}주)", "BUY_EXECUTOR")
            await self._execute_buy_order_with_retry(signal, current_price, quantity)
            debug_tracer.log_checkpoint("4단계 완료: 매수 주문 성공", "BUY_EXECUTOR")
            await self._clear_transient_defer_meta(signal.id)
            
        except Exception as e:
            logger.error(f"💰 [BUY_EXECUTOR] 신호 처리 중 오류 - {signal.stock_name}: {e}")
            await self._handle_signal_failure(signal, str(e))

    async def _defer_transient_failure(self, signal_id: int, reason: str) -> None:
        """일시 장애 — PENDING으로 되돌리거나 보류 한도 초과 시 FAILED."""
        try:
            for db in get_db():
                session: Session = db
                signal = session.query(PendingBuySignal).filter(
                    PendingBuySignal.id == signal_id
                ).first()
                if not signal:
                    break
                meta = parse_signal_meta(signal)
                defer_count = int(meta.get("transient_defer_count") or 0) + 1
                meta["transient_defer_count"] = defer_count
                meta["last_transient_reason"] = (reason or "")[:200]
                signal.additional_data = meta
                if defer_count > _MAX_TRANSIENT_DEFER:
                    signal.status = "FAILED"
                    signal.failure_reason = (reason or "일시 장애 재시도 한도 초과")[:255]
                    session.commit()
                    logger.warning(
                        f"💰 [BUY_EXECUTOR] 일시 장애 보류 한도 초과 → FAILED "
                        f"(ID {signal_id}, {defer_count}회): {reason}"
                    )
                    log_activity(
                        "BUY",
                        f"재시도 한도 초과 FAILED: {reason}",
                        "error",
                        stock_code=getattr(signal, "stock_code", None),
                    )
                else:
                    signal.status = "PENDING"
                    signal.failure_reason = None
                    session.commit()
                    logger.info(
                        f"💰 [BUY_EXECUTOR] 일시 장애 → PENDING 보류 "
                        f"(ID {signal_id}, {defer_count}/{_MAX_TRANSIENT_DEFER}): {reason}"
                    )
                    log_activity(
                        "BUY",
                        f"일시 장애 보류({defer_count}/{_MAX_TRANSIENT_DEFER}): {reason}",
                        "warn",
                        stock_code=getattr(signal, "stock_code", None),
                    )
                break
        except Exception as e:
            logger.error(f"💰 [BUY_EXECUTOR] 일시 장애 보류 처리 오류: {e}")
            await self._update_signal_status(signal_id, "FAILED", reason)

    async def _clear_transient_defer_meta(self, signal_id: int) -> None:
        """주문 성공 경로에서 일시 장애 카운터 정리."""
        try:
            for db in get_db():
                session: Session = db
                signal = session.query(PendingBuySignal).filter(
                    PendingBuySignal.id == signal_id
                ).first()
                if not signal:
                    break
                meta = parse_signal_meta(signal)
                if "transient_defer_count" not in meta and "last_transient_reason" not in meta:
                    break
                meta.pop("transient_defer_count", None)
                meta.pop("last_transient_reason", None)
                signal.additional_data = meta or None
                session.commit()
                break
        except Exception as e:
            logger.debug(f"💰 [BUY_EXECUTOR] transient meta 정리 스킵: {e}")

# 전역 인스턴스
buy_order_executor = BuyOrderExecutor()
